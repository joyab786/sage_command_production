# backend/api/auth_routes.py
"""
SageCommand V3 — Persistent Session & Revocation API Endpoints (Phase P3)
Base Prefix: /api/v3/auth

Endpoints:
- POST /session/exchange            Exchange verified IdP JWT for server-authoritative session + cookies
- POST /refresh                     Rotate refresh token atomically (replay triggers family/session revoke)
- POST /logout                      Revoke caller session & current jti atomically and clear cookies
- GET  /sessions                    List caller's own active sessions in (tenant_id, workspace_id)
- POST /sessions/{session_id}/revoke Revoke own session (or tenant/workspace session with session.admin)
- POST /users/{user_id}/suspend     Suspend/revoke user account & invalidate all sessions (user.suspend)
- POST /memberships/{membership_id}/revoke Revoke workspace membership & bound sessions (user.manage)
"""

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

try:
    from core import auth as auth_mod
    from core.auth import Identity, JWTAuthenticationProvider, get_current_identity, require_permission
    from core.config import IS_PRODUCTION, SAGE_AUTH_AUDIENCE, SAGE_AUTH_ISSUER, SAGE_SECRET_KEY
    from data.schemas.auth_session_contract import (
        AuthScopeMismatchError,
        AuthStoreUnavailableError,
        AuthUserStatus,
        RefreshTokenReplayError,
    )
    from data.schemas.authorization_contract import (
        AuthorizationContext,
        AuthorizationScope,
        AuthzDecisionEffect,
    )
    from services.auth_session_service import (
        ACCESS_COOKIE_NAME,
        CSRF_COOKIE_NAME,
        CSRF_HEADER_NAME,
        REFRESH_COOKIE_NAME,
        auth_session_service,
        generate_csrf_token,
        verify_csrf_double_submit,
    )
    from services.authorization_service import authorization_service
except ModuleNotFoundError:
    from backend.core import auth as auth_mod
    from backend.core.auth import Identity, JWTAuthenticationProvider, get_current_identity, require_permission
    from backend.core.config import IS_PRODUCTION, SAGE_AUTH_AUDIENCE, SAGE_AUTH_ISSUER, SAGE_SECRET_KEY
    from backend.data.schemas.auth_session_contract import (
        AuthScopeMismatchError,
        AuthStoreUnavailableError,
        AuthUserStatus,
        RefreshTokenReplayError,
    )
    from backend.data.schemas.authorization_contract import (
        AuthorizationContext,
        AuthorizationScope,
        AuthzDecisionEffect,
    )
    from backend.services.auth_session_service import (
        ACCESS_COOKIE_NAME,
        CSRF_COOKIE_NAME,
        CSRF_HEADER_NAME,
        REFRESH_COOKIE_NAME,
        auth_session_service,
        generate_csrf_token,
        verify_csrf_double_submit,
    )
    from backend.services.authorization_service import authorization_service

router = APIRouter(prefix="/api/v3/auth", tags=["Authentication & Sessions"])


class RefreshRequest(BaseModel):
    refresh_token: Optional[str] = Field(default=None, description="Opaque refresh token for non-browser API clients")
    tenant_id: str = Field(..., min_length=1)
    workspace_id: str = Field(..., min_length=1)


class RevokeRequest(BaseModel):
    reason: str = Field(default="admin_revoked", min_length=1, max_length=256)


class SuspendUserRequest(BaseModel):
    reason: str = Field(default="security_suspension", min_length=1, max_length=256)
    status: AuthUserStatus = Field(default=AuthUserStatus.SUSPENDED)


def _set_auth_cookies(response: Response, access_token: str, refresh_token: Optional[str], expires_in: int) -> str:
    # Issue HttpOnly access/refresh cookies plus a readable double-submit CSRF cookie.
    # Refresh cookie is path-scoped strictly to /api/v3/auth/refresh to limit exposure.
    csrf_token = generate_csrf_token()
    secure_flag = bool(auth_mod.IS_PRODUCTION)
    response.set_cookie(
        key=ACCESS_COOKIE_NAME,
        value=access_token,
        httponly=True,
        secure=secure_flag,
        samesite="strict",
        max_age=expires_in,
        path="/",
    )
    if refresh_token:
        response.set_cookie(
            key=REFRESH_COOKIE_NAME,
            value=refresh_token,
            httponly=True,
            secure=secure_flag,
            samesite="strict",
            max_age=86400,
            path="/api/v3/auth/refresh",
        )
    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=csrf_token,
        httponly=False,
        secure=secure_flag,
        samesite="strict",
        max_age=86400,
        path="/",
    )
    return csrf_token


def _clear_auth_cookies(response: Response) -> None:
    response.delete_cookie(key=ACCESS_COOKIE_NAME, path="/")
    response.delete_cookie(key=REFRESH_COOKIE_NAME, path="/api/v3/auth/refresh")
    response.delete_cookie(key=CSRF_COOKIE_NAME, path="/")


def _store_unavailable_response() -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        headers={"Retry-After": "5"},
        content={
            "success": False,
            "error": {
                "code": "AUTH_REVOCATION_STORE_UNAVAILABLE",
                "message": "Authentication verification service temporarily unavailable.",
            },
        },
    )


@router.post("/session/exchange", summary="Exchange verified external IdP JWT for server-authoritative session")
async def exchange_session(request: Request, response: Response):
    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Bearer IdP JWT is required for session exchange.")
    raw_idp_token = auth_header.split(" ", 1)[1].strip()

    provider = JWTAuthenticationProvider()
    ident = provider.authenticate_token(raw_idp_token)
    if not ident.tenant_id or not ident.workspace_id:
        raise HTTPException(status_code=401, detail="IdP token must carry tenant_id and workspace_id claims.")

    exp_dt = (
        datetime.fromtimestamp(ident.token_exp, tz=timezone.utc)
        if ident.token_exp is not None
        else datetime.now(timezone.utc)
    )
    try:
        tokens = auth_session_service.exchange_idp_session(
            user_id=ident.user_id,
            tenant_id=ident.tenant_id,
            workspace_id=ident.workspace_id,
            external_session_id=ident.session_id or "",
            access_jti=ident.jti or f"jti_{uuid.uuid4().hex}",
            token_exp=exp_dt,
            secret_key=auth_mod.SAGE_SECRET_KEY,
            issuer=auth_mod.SAGE_AUTH_ISSUER,
            audience=auth_mod.SAGE_AUTH_AUDIENCE,
        )
    except AuthStoreUnavailableError:
        return _store_unavailable_response()
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))

    csrf_token = _set_auth_cookies(
        response=response,
        access_token=tokens["access_token"],
        refresh_token=tokens.get("refresh_token"),
        expires_in=int(tokens["expires_in"]),
    )
    return {
        "success": True,
        "session_id": tokens["session_id"],
        "jti": tokens["jti"],
        "token_type": "bearer",
        "expires_in": tokens["expires_in"],
        "expires_at": tokens["expires_at"],
        "csrf_token": csrf_token,
    }


@router.post("/refresh", summary="Rotate opaque refresh token and issue short-lived access token")
async def refresh_session(body: RefreshRequest, request: Request, response: Response):
    cookie_rt = request.cookies.get(REFRESH_COOKIE_NAME)
    raw_rt = cookie_rt or body.refresh_token
    if not raw_rt or not raw_rt.strip():
        raise HTTPException(status_code=401, detail="Refresh token is required.")

    # Browser cookie-based refresh requires CSRF double-submit verification
    if cookie_rt:
        if not verify_csrf_double_submit(request.cookies.get(CSRF_COOKIE_NAME), request.headers.get(CSRF_HEADER_NAME)):
            raise HTTPException(status_code=403, detail="CSRF validation failed.")

    try:
        tokens = auth_session_service.refresh_tokens(
            raw_refresh_token=raw_rt.strip(),
            tenant_id=body.tenant_id.strip(),
            workspace_id=body.workspace_id.strip(),
            actor_user_id="refresh_client",
            secret_key=auth_mod.SAGE_SECRET_KEY,
            issuer=auth_mod.SAGE_AUTH_ISSUER,
            audience=auth_mod.SAGE_AUTH_AUDIENCE,
        )
    except RefreshTokenReplayError:
        _clear_auth_cookies(response)
        raise HTTPException(status_code=401, detail="REFRESH_REPLAY_DETECTED")
    except AuthScopeMismatchError as exc:
        _clear_auth_cookies(response)
        raise HTTPException(status_code=401, detail=str(exc))
    except AuthStoreUnavailableError:
        return _store_unavailable_response()
    except PermissionError as exc:
        _clear_auth_cookies(response)
        raise HTTPException(status_code=403, detail=str(exc))

    csrf_token = _set_auth_cookies(
        response=response,
        access_token=tokens["access_token"],
        refresh_token=tokens.get("refresh_token"),
        expires_in=int(tokens["expires_in"]),
    )
    return {
        "success": True,
        "session_id": tokens["session_id"],
        "jti": tokens["jti"],
        "token_type": "bearer",
        "expires_in": tokens["expires_in"],
        "expires_at": tokens["expires_at"],
        "csrf_token": csrf_token,
    }


@router.post("/logout", summary="Revoke caller's current session and access token jti")
async def logout(
    request: Request,
    response: Response,
    identity: Identity = Depends(get_current_identity),
):
    if not identity.session_id:
        raise HTTPException(status_code=401, detail="Active session context is required for logout.")

    token_exp = (
        datetime.fromtimestamp(identity.token_exp, tz=timezone.utc)
        if identity.token_exp is not None
        else None
    )
    auth_header = request.headers.get("Authorization")
    raw_access = None
    if auth_header and auth_header.startswith("Bearer "):
        raw_access = auth_header.split(" ", 1)[1].strip()
    else:
        raw_access = request.cookies.get(ACCESS_COOKIE_NAME)

    try:
        changed = auth_session_service.logout(
            session_id=identity.session_id,
            user_id=identity.user_id,
            tenant_id=identity.tenant_id,
            workspace_id=identity.workspace_id,
            jti=identity.jti,
            token_exp=token_exp,
            raw_access_token=raw_access,
        )
    except AuthStoreUnavailableError:
        return _store_unavailable_response()
    except AuthScopeMismatchError as exc:
        raise HTTPException(status_code=403, detail=str(exc))

    _clear_auth_cookies(response)
    return {"success": True, "session_id": identity.session_id, "revoked": changed}


@router.get("/sessions", summary="List caller's own active sessions")
async def list_my_sessions(
    active_only: bool = True,
    identity: Identity = Depends(require_permission("session.read")),
):
    try:
        sessions = auth_session_service.repository.list_user_sessions(
            user_id=identity.user_id,
            tenant_id=identity.tenant_id,
            workspace_id=identity.workspace_id,
            active_only=active_only,
        )
    except AuthStoreUnavailableError:
        return _store_unavailable_response()
    return {
        "success": True,
        "sessions": [s.model_dump(mode="json") for s in sessions],
        "total": len(sessions),
    }


@router.post("/sessions/{session_id}/revoke", summary="Revoke own session or scoped session (session.admin)")
async def revoke_session_endpoint(
    session_id: str,
    body: Optional[RevokeRequest] = None,
    identity: Identity = Depends(get_current_identity),
):
    if auth_mod.IS_PRODUCTION and identity.authentication_method == "jwt":
        identity = auth_mod._enforce_persistent_revocation(identity, bypass_cache=True)
    req_reason = body.reason if body else "user_revoked"
    try:
        target = auth_session_service.repository.get_session(session_id)
    except AuthStoreUnavailableError:
        return _store_unavailable_response()

    if not target:
        raise HTTPException(status_code=404, detail="Session not found.")
    if target.tenant_id != identity.tenant_id or target.workspace_id != identity.workspace_id:
        raise HTTPException(status_code=404, detail="Session not found.")

    # Self-service check vs explicit session.admin permission
    if target.user_id != identity.user_id:
        decision = authorization_service.evaluate(
            AuthorizationContext(
                identity=identity.to_user_identity(),
                required_permission="session.admin",
                scope=AuthorizationScope(
                    tenant_id=identity.tenant_id,
                    workspace_id=identity.workspace_id,
                    session_id=identity.session_id,
                ),
            )
        )
        if decision.effect != AuthzDecisionEffect.ALLOW:
            raise HTTPException(status_code=403, detail="Insufficient permissions to revoke another user's session.")
    else:
        decision = authorization_service.evaluate(
            AuthorizationContext(
                identity=identity.to_user_identity(),
                required_permission="session.revoke",
                scope=AuthorizationScope(
                    tenant_id=identity.tenant_id,
                    workspace_id=identity.workspace_id,
                    session_id=identity.session_id,
                ),
            )
        )
        if decision.effect != AuthzDecisionEffect.ALLOW:
            raise HTTPException(status_code=403, detail="Insufficient permissions to revoke session.")

    try:
        changed = auth_session_service.revoke_session(
            session_id=session_id,
            actor_user_id=identity.user_id,
            tenant_id=identity.tenant_id,
            workspace_id=identity.workspace_id,
            reason=req_reason,
        )
    except AuthStoreUnavailableError:
        return _store_unavailable_response()
    except AuthScopeMismatchError as exc:
        raise HTTPException(status_code=403, detail=str(exc))

    return {"success": True, "session_id": session_id, "revoked": changed}


@router.post("/users/{user_id}/suspend", summary="Suspend or revoke user account (user.suspend)")
async def suspend_user_endpoint(
    user_id: str,
    body: SuspendUserRequest,
    identity: Identity = Depends(require_permission("user.suspend")),
):
    if body.status not in (AuthUserStatus.SUSPENDED, AuthUserStatus.REVOKED):
        raise HTTPException(status_code=400, detail="Status must be SUSPENDED or REVOKED.")
    try:
        revoked_count = auth_session_service.suspend_user(
            user_id=user_id,
            actor_user_id=identity.user_id,
            tenant_id=identity.tenant_id,
            workspace_id=identity.workspace_id,
            reason=body.reason,
            new_status=body.status,
        )
    except AuthStoreUnavailableError:
        return _store_unavailable_response()
    except AuthScopeMismatchError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return {"success": True, "user_id": user_id, "status": body.status.value, "revoked_sessions": revoked_count}


@router.post("/memberships/{membership_id}/revoke", summary="Revoke workspace membership (user.manage)")
async def revoke_membership_endpoint(
    membership_id: str,
    body: Optional[RevokeRequest] = None,
    identity: Identity = Depends(require_permission("user.manage")),
):
    reason = body.reason if body else "membership_revoked"
    try:
        revoked_count = auth_session_service.revoke_membership(
            membership_id=membership_id,
            actor_user_id=identity.user_id,
            tenant_id=identity.tenant_id,
            workspace_id=identity.workspace_id,
            reason=reason,
        )
    except AuthStoreUnavailableError:
        return _store_unavailable_response()
    except AuthScopeMismatchError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return {"success": True, "membership_id": membership_id, "revoked_sessions": revoked_count}
