# backend/api/websocket.py
import json
import asyncio
import time
import uuid
from datetime import datetime, timezone
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from langchain_core.messages import HumanMessage

try:
    from core import auth as auth_mod
    from core.config import (
        SAGE_AUTH_ENABLED,
        IS_PRODUCTION,
        SAGE_MAX_REQUEST_SIZE,
        DEFAULT_DB_PATH,
        SAGE_WS_REAUTH_INTERVAL_SECONDS,
    )
    from core.auth import get_auth_provider, Identity
    from data.schemas.auth_session_contract import AuthStoreUnavailableError
    from governance.audit import log_security_event
    from governance.redaction import sanitize_log_message
    from graph.builder import sage_app
    from governance.rbac import is_high_risk_action
    from services.auth_session_service import ACCESS_COOKIE_NAME, auth_session_service
    from services.connection_manager import db_manager
    from services.execution_gateway import execution_gateway
    from data.schemas.execution_contract import ExecutionRequest
    from services.action_store import action_store
    from data.schemas.action_contract import ActionStatus
    from tools.verification_tools import active_verification_identity
except (ImportError, ModuleNotFoundError):
    from backend.core import auth as auth_mod
    from backend.core.config import (
        SAGE_AUTH_ENABLED,
        IS_PRODUCTION,
        SAGE_MAX_REQUEST_SIZE,
        DEFAULT_DB_PATH,
        SAGE_WS_REAUTH_INTERVAL_SECONDS,
    )
    from backend.core.auth import get_auth_provider, Identity
    from backend.data.schemas.auth_session_contract import AuthStoreUnavailableError
    from backend.governance.audit import log_security_event
    from backend.governance.redaction import sanitize_log_message
    from backend.graph.builder import sage_app
    from backend.governance.rbac import is_high_risk_action
    from backend.services.auth_session_service import ACCESS_COOKIE_NAME, auth_session_service
    from backend.services.connection_manager import db_manager
    from backend.services.execution_gateway import execution_gateway
    from backend.data.schemas.execution_contract import ExecutionRequest
    from backend.services.action_store import action_store
    from backend.data.schemas.action_contract import ActionStatus
    from backend.tools.verification_tools import active_verification_identity

router = APIRouter()

def _invoke_graph(input_state, config):
    """Runs sage_app.invoke() synchronously in a background thread."""
    return sage_app.invoke(input_state, config=config)

def _get_state(config):
    """Runs sage_app.get_state() synchronously in a background thread."""
    return sage_app.get_state(config)


def _verify_ws_live_identity(identity: Identity, bypass_cache: bool = False):
    """Re-checks expiry and persistent revocation for active WebSocket identities.

    Returns (ok: bool, close_code: int, reason_code: str).
    """
    # Always reject expired tokens; in production JWT mode, also re-check persistent revocation
    # and refresh server-authoritative roles/plants/clearance on the open WebSocket identity.
    if identity.token_exp is not None and time.time() >= identity.token_exp:
        return False, 1008, "TOKEN_EXPIRED"
    if not (auth_mod.IS_PRODUCTION and identity.authentication_method == "jwt"):
        return True, 1000, "ACTIVE"
    if not identity.jti or not identity.session_id or identity.token_iat is None:
        return False, 1008, "MISSING_REQUIRED_SESSION_CLAIMS"
    try:
        res = auth_session_service.verify_active_access(
            jti=identity.jti,
            session_id=identity.session_id,
            user_id=identity.user_id,
            tenant_id=identity.tenant_id,
            workspace_id=identity.workspace_id,
            token_iat=datetime.fromtimestamp(identity.token_iat, tz=timezone.utc),
            bypass_cache=bypass_cache,
        )
    except AuthStoreUnavailableError:
        return False, 1011, "AUTH_REVOCATION_STORE_UNAVAILABLE"
    if not res.allowed:
        return False, 1008, res.reason.value
    # Refresh server-authoritative attributes on the live socket identity
    identity.roles = list(res.roles)
    identity.assigned_plants = list(res.assigned_plants)
    identity.clearance_level = int(res.clearance_level)
    identity.status = "ACTIVE"
    return True, 1000, "ACTIVE"


@router.websocket("/ws/sage")
async def websocket_endpoint(websocket: WebSocket):
    # Handshake Auth Token Inspection
    # Production prohibits ?token= query parameter to prevent URL/access-log leakage.
    query_token = websocket.query_params.get("token")
    if query_token and auth_mod.IS_PRODUCTION:
        log_security_event("WEBSOCKET_AUTH_FAILURE", {
            "reason": "Query-parameter token rejected in production",
            "client": str(websocket.client)
        }, severity="WARNING")
        await websocket.close(code=1008)
        return

    token = None if auth_mod.IS_PRODUCTION else query_token
    if not token:
        auth_header = websocket.headers.get("authorization")
        if auth_header and auth_header.startswith("Bearer "):
            token = auth_header.split(" ", 1)[1].strip()
    if not token:
        ws_cookies = getattr(websocket, "cookies", {}) or {}
        token = ws_cookies.get(ACCESS_COOKIE_NAME)
    if not token:
        proto_hdr = websocket.headers.get("sec-websocket-protocol")
        if proto_hdr:
            parts = [p.strip() for p in proto_hdr.split(",") if p.strip()]
            if len(parts) >= 2 and parts[0].lower() == "bearer":
                token = parts[1]

    provider = get_auth_provider()
    try:
        if token:
            identity = provider.authenticate_token(token)
        elif not SAGE_AUTH_ENABLED and not auth_mod.IS_PRODUCTION:
            identity = Identity(
                user_id="dev_ws_user",
                tenant_id="tenant_default",
                workspace_id="workspace_default",
                roles=["operator", "manager"],
                assigned_plants=["plant_01"],
                status="ACTIVE",
                authentication_method="dev_mode",
            )
        else:
            identity = provider.authenticate_token("")
    except Exception as auth_err:
        log_security_event("WEBSOCKET_AUTH_FAILURE", {
            "reason": str(auth_err),
            "client": str(websocket.client)
        }, severity="WARNING")
        # Reject connection with Policy Violation code
        await websocket.close(code=1008)
        return

    # HARDENING RULE: A client query parameter or header must NOT supply a session for a JWT identity.
    if not identity.is_server_authoritative:
        session_val = (
            identity.session_id
            or websocket.query_params.get("session_id")
            or websocket.query_params.get("x-session-id")
            or websocket.headers.get("x-session-id")
            or websocket.headers.get("X-Session-ID")
        )
        identity.session_id = session_val or None

    # Fail closed on missing session identity
    if not identity.session_id:
        log_security_event("WEBSOCKET_AUTH_FAILURE", {
            "reason": "Missing required session identity",
            "client": str(websocket.client),
            "user_id": identity.user_id
        }, severity="WARNING")
        await websocket.close(code=1008)
        return

    # Handshake persistent revocation check (always bypass cache at connect)
    ok_live, close_code, reason_code = await asyncio.to_thread(_verify_ws_live_identity, identity, True)
    if not ok_live:
        log_security_event("WEBSOCKET_AUTH_FAILURE", {
            "reason": reason_code,
            "user_id": identity.user_id,
            "session_id": identity.session_id,
            "client": str(websocket.client)
        }, severity="WARNING")
        await websocket.close(code=close_code)
        return

    await websocket.accept()
    websocket.state.identity = identity
    active_workspace = identity.workspace_id or "workspace_default"
    conn_id = f"ws_{uuid.uuid4().hex}"
    revoke_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    auth_session_service.ws_registry.register(
        conn_id=conn_id,
        session_id=identity.session_id,
        jti=identity.jti or "",
        user_id=identity.user_id,
        tenant_id=identity.tenant_id,
        workspace_id=active_workspace,
        loop=loop,
        revoke_event=revoke_event,
    )

    # Initialize session database connection in DatabaseConnectionManager
    db_manager.create_connection(
        tenant_id=identity.tenant_id,
        workspace_id=active_workspace,
        session_id=identity.session_id,
        connection_string=f"sqlite:///{DEFAULT_DB_PATH}",
        connection_id="sqlite_main"
    )

    log_security_event("WEBSOCKET_CONNECT", {
        "user_id": identity.user_id,
        "roles": identity.roles,
        "client": str(websocket.client)
    })

    # Server-authoritative session-scoped thread ID (not process memory address)
    thread_id = f"{identity.tenant_id}:{active_workspace}:{identity.session_id}:{conn_id}"
    config = {"configurable": {"thread_id": thread_id}}

    async def _reauth_watchdog():
        interval = max(1, int(SAGE_WS_REAUTH_INTERVAL_SECONDS))
        while True:
            try:
                await asyncio.wait_for(revoke_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass
            revoke_event.clear()
            ok_chk, c_code, r_code = await asyncio.to_thread(_verify_ws_live_identity, identity, True)
            if not ok_chk:
                log_security_event("WEBSOCKET_REVOKED_DISCONNECT", {
                    "user_id": identity.user_id,
                    "session_id": identity.session_id,
                    "reason": r_code,
                }, severity="WARNING")
                try:
                    await websocket.send_text(json.dumps({"type": "auth_revoked", "reason": r_code}))
                except Exception:
                    pass
                try:
                    await websocket.close(code=c_code)
                except Exception:
                    pass
                return

    watchdog_task = asyncio.create_task(_reauth_watchdog())

    try:
        while True:
            data = await websocket.receive_text()

            # Message Payload Size Limit Validation
            if len(data) > SAGE_MAX_REQUEST_SIZE:
                log_security_event("WEBSOCKET_PAYLOAD_TOO_LARGE", {
                    "user_id": identity.user_id,
                    "payload_size": len(data),
                    "max_allowed": SAGE_MAX_REQUEST_SIZE
                }, severity="WARNING")
                await websocket.send_text(json.dumps({
                    "type": "error",
                    "message": f"Message payload exceeds maximum allowed size ({SAGE_MAX_REQUEST_SIZE} bytes)."
                }))
                continue

            payload = json.loads(data)
            command = payload.get("command")

            # Re-verify revocation/expiry before EVERY command (bypass cache on approve/execute)
            ok_cmd, c_code, r_code = await asyncio.to_thread(
                _verify_ws_live_identity, identity, command in ("approve", "execute")
            )
            if not ok_cmd:
                log_security_event("WEBSOCKET_REVOKED_COMMAND_BLOCKED", {
                    "user_id": identity.user_id,
                    "session_id": identity.session_id,
                    "command": command,
                    "reason": r_code,
                }, severity="WARNING")
                await websocket.send_text(json.dumps({"type": "auth_revoked", "reason": r_code}))
                await websocket.close(code=c_code)
                break

            if command == "chat":
                user_input = payload.get("text")
                
                # Send a processing update to the UI
                await websocket.send_text(json.dumps({"type": "node_update", "node": "Strategic Copilot"}))
                await websocket.send_text(json.dumps({"type": "node_active", "node": "copilot_agent"}))
                
                # --- INVOKE THE LANGGRAPH AGENT IN A BACKGROUND THREAD ---
                try:
                    input_state = {
                        "messages": [HumanMessage(content=user_input)],
                        "tenant_id": identity.tenant_id,
                        "workspace_id": active_workspace,
                        "session_id": identity.session_id,
                        "connection_id": "sqlite_main"
                    }
                    with active_verification_identity(identity):
                        result = await asyncio.to_thread(_invoke_graph, input_state, config)
                    
                    # Intercept Security Intrusion Threat Detection
                    if result and result.get("security_status") == "CRITICAL_THREAT":
                        threat_details = result.get("threat_details", "Malicious input pattern detected.")
                        print(f" [Security Alert] Broadcasting intrusion alert: {threat_details}")
                        await websocket.send_text(json.dumps({
                            "type": "security_alert",
                            "threat_level": "CRITICAL",
                            "details": threat_details
                        }))
                        await websocket.send_text(json.dumps({
                            "type": "log",
                            "message": f"[SECURITY ALERT] > Graph execution halted by Security Agent: {threat_details}"
                        }))
                    else:
                        # Emit tool node telemetry if tools were called
                        messages = result.get("messages", [])
                        for msg in messages:
                            if getattr(msg, 'tool_calls', None):
                                await websocket.send_text(json.dumps({"type": "node_active", "node": "tools"}))
                                await asyncio.sleep(0.05)
                                await websocket.send_text(json.dumps({"type": "node_active", "node": "copilot_agent"}))
                                await asyncio.sleep(0.05)
                        
                        # Extract the last AI message from the result
                        final_text = "No response generated."
                        for msg in reversed(messages):
                            if hasattr(msg, 'content') and msg.content and not getattr(msg, 'tool_calls', None):
                                final_text = msg.content
                                break
                        
                        await websocket.send_text(json.dumps({
                            "type": "chat_response", 
                            "text": final_text
                        }))
                except Exception as e:
                    error_msg = f"Agent error: {sanitize_log_message(str(e))}"
                    print(f" Agent invocation error: {e}")
                    await websocket.send_text(json.dumps({
                        "type": "chat_response",
                        "text": error_msg
                    }))

            elif command == "diagnostics_upload":
                image_data = payload.get("image_data")
                await websocket.send_text(json.dumps({"type": "node_update", "node": "Vision Diagnostics Agent"}))
                await websocket.send_text(json.dumps({"type": "node_active", "node": "vision_diagnostics_agent"}))
                
                try:
                    diag_config = {"configurable": {"thread_id": f"diag-{thread_id}"}}
                    input_state = {"image_data": image_data, "messages": []}
                    
                    def _stream_diag():
                        return list(sage_app.stream(input_state, config=diag_config, stream_mode="updates"))

                    events = await asyncio.to_thread(_stream_diag)
                    for event in events:
                        for node_name in event.keys():
                            await websocket.send_text(json.dumps({
                                "type": "node_active",
                                "node": node_name
                            }))
                            await asyncio.sleep(0.05)

                    state_snapshot = await asyncio.to_thread(_get_state, diag_config)
                    final_state = state_snapshot.values if state_snapshot else {}
                    
                    vision_result = final_state.get("vision_finding", {})
                    strategies = final_state.get("generated_strategies", [])
                    best = final_state.get("utility_evaluation", {})

                    if vision_result:
                        await websocket.send_text(json.dumps({
                            "type": "vision_result",
                            "data": vision_result
                        }))

                    if state_snapshot and state_snapshot.next and "execution" in state_snapshot.next:
                        await websocket.send_text(json.dumps({
                            "type": "graph_status",
                            "status": "INTERRUPTED",
                            "node": "execution"
                        }))
                        await websocket.send_text(json.dumps({
                            "type": "guardrail_interrupt",
                            "payload": {
                                "action": best.get("action", strategies[0]["action"] if strategies else "Order hardware replacement part."),
                                "justification": best.get("justification", f"Vision finding: {vision_result.get('part_identified')} - {vision_result.get('damage_assessment')}"),
                                "proposed_action": final_state.get("proposed_action")
                            }
                        }))
                except Exception as e:
                    print(f" Vision diagnostics error: {e}")
                    await websocket.send_text(json.dumps({
                        "type": "log",
                        "message": f"[ERROR] > Multi-modal hardware diagnostics failed: {sanitize_log_message(str(e))}"
                    }))

            elif command == "scan":
                # Trigger Autonomous Pipeline Telemetry
                await websocket.send_text(json.dumps({
                    "type": "node_update", "node": "Discovery Agent"
                }))
                try:
                    scan_config = {"configurable": {"thread_id": f"scan-{thread_id}"}}
                    input_state = {
                        "messages": [],
                        "tenant_id": identity.tenant_id,
                        "workspace_id": active_workspace,
                        "session_id": identity.session_id,
                        "connection_id": "sqlite_main",
                    }
                    
                    # Stream LangGraph node updates in real-time
                    def _stream_graph():
                        return list(sage_app.stream(input_state, config=scan_config, stream_mode="updates"))

                    events = await asyncio.to_thread(_stream_graph)
                    
                    # Broadcast active node telemetry events to frontend
                    for event in events:
                        for node_name in event.keys():
                            await websocket.send_text(json.dumps({
                                "type": "node_active",
                                "node": node_name
                            }))
                            await asyncio.sleep(0.05)  # Small delay for UI animation

                    # Check for Human-in-the-Loop interrupt gate before execution
                    state_snapshot = await asyncio.to_thread(_get_state, scan_config)
                    if state_snapshot.next and "execution" in state_snapshot.next:
                        await websocket.send_text(json.dumps({
                            "type": "graph_status",
                            "status": "INTERRUPTED",
                            "node": "execution"
                        }))
                        
                    final_state = state_snapshot.values if state_snapshot else {}
                    
                    if final_state.get("security_status") == "CRITICAL_THREAT":
                        threat_details = final_state.get("threat_details", "Malicious telemetry or scan anomaly pattern detected.")
                        print(f" [Security Alert] Autonomous scan halted by intrusion detection: {threat_details}")
                        await websocket.send_text(json.dumps({
                            "type": "security_alert",
                            "threat_level": "CRITICAL",
                            "details": threat_details
                        }))
                        await websocket.send_text(json.dumps({
                            "type": "log",
                            "message": f"[SECURITY ALERT] > Autonomous scan halted by Security Agent: {threat_details}"
                        }))
                        return

                    anomaly = final_state.get("anomaly_details", {})
                    blast_radius = final_state.get("blast_radius_analysis", {})
                    strategies = final_state.get("generated_strategies", [])
                    best = final_state.get("utility_evaluation", {})
                    
                    # Emit standardized Blast Radius Data event
                    if blast_radius:
                        await websocket.send_text(json.dumps({
                            "type": "blast_radius_data",
                            "data": blast_radius
                        }))

                    # Evaluate policy for proposed action
                    prop_action_data = final_state.get("proposed_action")
                    policy_decision_data = None
                    if prop_action_data and isinstance(prop_action_data, dict):
                        try:
                            from services.policy_service import policy_service
                            from services.action_store import action_store
                            from data.schemas.policy_contract import PolicyEvaluationContext
                            
                            act_id = prop_action_data.get("action_id")
                            stored_act = action_store.get(act_id) if act_id else None
                            if stored_act:
                                pol_ctx = PolicyEvaluationContext(
                                    tenant_id=identity.tenant_id,
                                    workspace_id=active_workspace,
                                    session_id=identity.session_id,
                                    user_id=identity.user_id,
                                    plant_id=stored_act.target.plant_id,
                                    roles=identity.roles,
                                    data_mode=stored_act.data_mode
                                )
                                pol_dec = policy_service.evaluate(stored_act, pol_ctx, persist_decision=True)
                                policy_decision_data = pol_dec.model_dump()
                        except Exception as pol_err:
                            print(f"Policy evaluation notice in websocket: {pol_err}")

                    await websocket.send_text(json.dumps({
                        "type": "guardrail_interrupt",
                        "payload": {
                            "action": best.get("action", strategies[0]["action"] if strategies else "No action determined"),
                            "justification": best.get("justification", anomaly.get("details", "Anomaly detected during scan.")),
                            "proposed_action": final_state.get("proposed_action"),
                            "policy_decision": policy_decision_data
                        }
                    }))

                    if policy_decision_data:
                        await websocket.send_text(json.dumps({
                            "type": "policy_decision",
                            "decision": policy_decision_data
                        }))

                except Exception as e:
                    print(f" Scan pipeline error: {e}")
                    await websocket.send_text(json.dumps({
                        "type": "guardrail_interrupt",
                        "payload": {
                            "action": "Manual Inspection Required",
                            "justification": f"Autonomous scan encountered an error: {sanitize_log_message(str(e))}"
                        }
                    }))
                
            elif command == "approve":
                user_role = payload.get("user_role", identity.roles[0] if identity.roles else "operator").lower()
                scan_config = {"configurable": {"thread_id": f"scan-{thread_id}"}}
                
                # Retrieve current state snapshot to inspect pending action and session context
                state_snapshot = await asyncio.to_thread(_get_state, scan_config)
                final_state = state_snapshot.values if state_snapshot else {}
                eval_payload = final_state.get("utility_evaluation", {})
                proposed_action = final_state.get("proposed_action") or {}
                
                action_tenant = proposed_action.get("tenant_id") or final_state.get("tenant_id") or identity.tenant_id
                action_session = proposed_action.get("session_id") or final_state.get("session_id") or identity.session_id

                # Session & Tenant Matching Security Guardrail
                if identity.tenant_id != action_tenant or identity.session_id != action_session:
                    log_security_event("WEBSOCKET_APPROVAL_DENIED", {
                        "user_id": identity.user_id,
                        "reason": "Tenant or Session mismatch during approval attempt",
                        "identity_tenant": identity.tenant_id,
                        "action_tenant": action_tenant
                    }, severity="WARNING")
                    await websocket.send_text(json.dumps({
                        "type": "unauthorized",
                        "message": "[GOVERNANCE DENIED] > Session or tenant mismatch. Cross-session approval rejected.",
                        "status": "DENIED"
                    }))
                    continue

                high_risk = is_high_risk_action(eval_payload)
                
                # RBAC Clearance Validation: Check identity roles and requested role for high-risk approval
                if high_risk and ("manager" not in identity.roles or user_role != "manager"):
                    log_security_event("WEBSOCKET_RBAC_DENIED", {
                        "user_id": identity.user_id,
                        "action": eval_payload.get("action"),
                        "roles": identity.roles
                    }, severity="WARNING")
                    print(f" [RBAC Denied] Identity '{identity.user_id}' with roles {identity.roles} attempted approval on high-risk action: {eval_payload.get('action')}")
                    await websocket.send_text(json.dumps({
                        "type": "unauthorized",
                        "message": "[RBAC DENIED] > Authorization rejected. High-risk operations require Manager role clearance.",
                        "required_role": "manager",
                        "current_role": user_role,
                        "status": "DENIED"
                    }))
                    await websocket.send_text(json.dumps({
                        "type": "log",
                        "message": f"[SECURITY WARNING] > Blocked approval attempt by role '{user_role.upper()}'. Manager role required."
                    }))
                    continue

                # Execution Gateway Integration: If action_id exists in proposed_action or action_store
                target_action_id = proposed_action.get("action_id")
                if target_action_id:
                    try:
                        act = action_store.get_by_id(target_action_id, identity.tenant_id)
                        if act and act.status != ActionStatus.APPROVED:
                            action_store.update_status(target_action_id, identity.tenant_id, ActionStatus.APPROVED)
                    except Exception:
                        pass

                log_security_event("WEBSOCKET_APPROVAL_REGISTERED", {
                    "user_id": identity.user_id,
                    "action_id": target_action_id or "act_unspecified",
                    "status": "APPROVED"
                }, severity="INFO")

                await websocket.send_text(json.dumps({
                    "type": "log",
                    "message": f"[GOVERNANCE] > Authorized by {user_role.upper()}. Resuming agent graph verification stage..."
                }))
                await websocket.send_text(json.dumps({"type": "node_active", "node": "execution"}))
                
                try:
                    # Resume LangGraph agent through execution boundary guard
                    result = await asyncio.to_thread(_invoke_graph, None, scan_config)
                    
                    await websocket.send_text(json.dumps({"type": "status", "status": "ONLINE"}))
                    await websocket.send_text(json.dumps({
                        "type": "log",
                        "message": "[GOVERNANCE] > Action approved and verified by Execution Gateway."
                    }))
                except Exception as e:
                    await websocket.send_text(json.dumps({"type": "status", "status": "ONLINE"}))
                    await websocket.send_text(json.dumps({"type": "log", "message": f"[ERROR] > Pipeline resumption error: {sanitize_log_message(str(e))}"}))

            elif command == "execute":
                target_action_id = payload.get("action_id")
                target_tx_id = payload.get("transaction_id")
                try:
                    if target_tx_id:
                        res = await asyncio.to_thread(
                            execution_gateway.execute_transaction,
                            target_tx_id,
                            identity,
                            ExecutionRequest(transaction_id=target_tx_id, dry_run=payload.get("dry_run", False))
                        )
                    elif target_action_id:
                        res = await asyncio.to_thread(
                            execution_gateway.execute_action,
                            target_action_id,
                            identity,
                            ExecutionRequest(action_id=target_action_id, dry_run=payload.get("dry_run", False))
                        )
                    else:
                        await websocket.send_text(json.dumps({
                            "type": "error",
                            "message": "Neither action_id nor transaction_id specified for execution."
                        }))
                        continue

                    await websocket.send_text(json.dumps({
                        "type": "execution_result",
                        "payload": res.model_dump()
                    }))
                    await websocket.send_text(json.dumps({
                        "type": "log",
                        "message": f"[EXECUTION GATEWAY] > Execution {res.execution_id} succeeded with {res.affected_rows} rows affected."
                    }))
                except Exception as e:
                    await websocket.send_text(json.dumps({
                        "type": "error",
                        "message": f"[EXECUTION FAILED] > {sanitize_log_message(str(e))}"
                    }))

            elif command == "get_history":
                try:
                    scan_config = {"configurable": {"thread_id": f"scan-{thread_id}"}}
                    def _fetch_history():
                        history = []
                        for snapshot in sage_app.get_state_history(scan_config):
                            ckpt_id = snapshot.config.get("configurable", {}).get("checkpoint_id")
                            if ckpt_id:
                                next_nodes = list(snapshot.next) if snapshot.next else []
                                history.append({
                                    "checkpoint_id": ckpt_id,
                                    "next": next_nodes,
                                    "created_at": snapshot.metadata.get("created_at") if snapshot.metadata else None,
                                    "step": snapshot.metadata.get("step") if snapshot.metadata else None
                                })
                        return history

                    history_data = await asyncio.to_thread(_fetch_history)
                    await websocket.send_text(json.dumps({
                        "type": "checkpoint_history",
                        "history": history_data
                    }))
                except Exception as e:
                    print(f" Error fetching checkpoint history: {e}")
                    await websocket.send_text(json.dumps({
                        "type": "log",
                        "message": f"[ERROR] > Failed to fetch checkpoint history: {sanitize_log_message(str(e))}"
                    }))

            elif command in ("revert_checkpoint", "rollback"):
                target_checkpoint_id = payload.get("checkpoint_id")
                if not target_checkpoint_id:
                    await websocket.send_text(json.dumps({
                        "type": "log",
                        "message": "[ERROR] > No checkpoint_id provided for state reversion."
                    }))
                else:
                    try:
                        scan_config = {"configurable": {"thread_id": f"scan-{thread_id}", "checkpoint_id": target_checkpoint_id}}
                        await websocket.send_text(json.dumps({
                            "type": "log",
                            "message": f"[SYSTEM] > Reverting agent state snapshot to checkpoint '{target_checkpoint_id[:8]}...' (LangGraph checkpoint state reversion only; industrial database rollback remains governed by Transaction Architecture)."
                        }))

                        result = await asyncio.to_thread(_invoke_graph, None, scan_config)
                        
                        await websocket.send_text(json.dumps({
                            "type": "status",
                            "status": "ONLINE"
                        }))
                        await websocket.send_text(json.dumps({
                            "type": "log",
                            "message": f"[SUCCESS] > State snapshot successfully reverted to checkpoint {target_checkpoint_id[:8]}."
                        }))
                    except Exception as e:
                        print(f" Checkpoint reversion error: {e}")
                        await websocket.send_text(json.dumps({
                            "type": "log",
                            "message": f"[ERROR] > Reversion to checkpoint failed: {sanitize_log_message(str(e))}"
                        }))

    except WebSocketDisconnect:
        log_security_event("WEBSOCKET_DISCONNECT", {
            "user_id": identity.user_id,
            "client": str(websocket.client)
        })
        print(f"UI Disconnected from Cortex (User: {identity.user_id}).")
    finally:
        watchdog_task.cancel()
        auth_session_service.ws_registry.unregister(conn_id)

