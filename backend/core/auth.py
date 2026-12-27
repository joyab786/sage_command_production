# backend/core/auth.py
"""
SageCommand V3 — Authentication & Identity Context Provider
Integrates with RBAC + ABAC Authorization Architecture.
Maintains full backward compatibility with development tokens and role checks.
"""

import uuid
import time
from datetime import datetime, timezone
import jwt
from abc import ABC, abstractmethod
from typing import List, Optional, Dict, Any, Tuple
from pydantic import BaseModel, Field
from fastapi import Request, HTTPException, Depends, status, Security
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials

# Dual import shim supports running both from backend/ (PYTHONPATH=backend) and repo root (backend.*).
try:
    from core.config import (
        SAGE_ENV,
        SAGE_DEBUG,
        SAGE_ALLOWED_ORIGINS,
        SAGE_AUTH_ENABLED,
        SAGE_AUTH_PROVIDER,
        SAGE_SECRET_KEY,
        IS_PRODUCTION,
        SAGE_AUTH_ISSUER,
        SAGE_AUTH_AUDIENCE,
        SAGE_JWT_ALGORITHMS,
        SAGE_AUTH_SESSION_CLAIM,
        SAGE_AUTH_REVOCATION_DB_URL,
        SAGE_AUTH_CLUSTER_MODE,
        SAGE_AUTH_CACHE_TTL_SECONDS,
        SAGE_JWT_MAX_TTL_SECONDS,
        SAGE_JWT_LEEWAY_SECONDS,
        SAGE_AUTH_CLOCK_SKEW_GRACE_SECONDS,
    )
    from governance.audit import log_security_event
    from data.schemas.authorization_contract import (
        UserIdentity,
        UserStatus,
        AuthorizationScope,
        AuthorizationContext,
        AuthzDecisionEffect,
        AuthzReasonCode
    )
    from data.schemas.auth_session_contract import (
        AuthAccessReason,
        AuthStoreUnavailableError,
        validate_jti,
    )
    from migrations.auth_revocation.runner import LATEST_AUTH_SCHEMA_VERSION
    from services.authorization_service import authorization_service
    from services.auth_session_service import (
        ACCESS_COOKIE_NAME,
        CSRF_COOKIE_NAME,
        CSRF_HEADER_NAME,
        SENSITIVE_PERMISSIONS,
        auth_session_service,
        verify_csrf_double_submit,
    )
except ModuleNotFoundError:
    from backend.core.config import (
        SAGE_ENV,
        SAGE_DEBUG,
        SAGE_ALLOWED_ORIGINS,
        SAGE_AUTH_ENABLED,
        SAGE_AUTH_PROVIDER,
        SAGE_SECRET_KEY,
        IS_PRODUCTION,
        SAGE_AUTH_ISSUER,
        SAGE_AUTH_AUDIENCE,
        SAGE_JWT_ALGORITHMS,
        SAGE_AUTH_SESSION_CLAIM,
        SAGE_AUTH_REVOCATION_DB_URL,
        SAGE_AUTH_CLUSTER_MODE,
        SAGE_AUTH_CACHE_TTL_SECONDS,
        SAGE_JWT_MAX_TTL_SECONDS,
        SAGE_JWT_LEEWAY_SECONDS,
        SAGE_AUTH_CLOCK_SKEW_GRACE_SECONDS,
    )
    from backend.governance.audit import log_security_event
    from backend.data.schemas.authorization_contract import (
        UserIdentity,
        UserStatus,
        AuthorizationScope,
        AuthorizationContext,
        AuthzDecisionEffect,
        AuthzReasonCode
    )
    from backend.data.schemas.auth_session_contract import (
        AuthAccessReason,
        AuthStoreUnavailableError,
        validate_jti,
    )
    from backend.migrations.auth_revocation.runner import LATEST_AUTH_SCHEMA_VERSION
    from backend.services.authorization_service import authorization_service
    from backend.services.auth_session_service import (
        ACCESS_COOKIE_NAME,
        CSRF_COOKIE_NAME,
        CSRF_HEADER_NAME,
        SENSITIVE_PERMISSIONS,
        auth_session_service,
        verify_csrf_double_submit,
    )

security_scheme = HTTPBearer(auto_error=False)

# Allowlist of fixed dev/test tokens checked by verify_production_boot_guards() to prove none are reachable in prod.
DEV_MOCK_TOKENS = {
    "operator_token",
    "manager_token",
    "admin_token",
    "security_token",
    "viewer_token",
    "safety_token",
    "test_token_tenant_a",
    "test_token_tenant_b",
}


class Identity(BaseModel):
    """Authenticated user/session identity context.

    Fail-closed / least-privilege defaults ensure missing fields can NEVER
    grant default tenant/workspace scope, roles, permissions, wildcard plant
    access, or active status.
    """
    user_id: str = Field(default="")
    tenant_id: str = Field(default="")
    workspace_id: str = Field(default="")
    roles: List[str] = Field(default_factory=list)
    permissions: List[str] = Field(default_factory=list)
    session_id: Optional[str] = Field(default=None)
    jti: Optional[str] = Field(default=None)
    token_iat: Optional[int] = Field(default=None)
    token_exp: Optional[int] = Field(default=None)
    authentication_method: str = Field(default="unauthenticated")
    status: str = Field(default="PENDING")
    assigned_plants: Optional[List[str]] = Field(default_factory=list)
    clearance_level: int = Field(default=1)
    is_server_authoritative: bool = Field(default=False)

    def to_user_identity(self) -> UserIdentity:
        """Converts Identity to canonical UserIdentity for RBAC/ABAC evaluation.

        Fails closed: unrecognized/corrupt account status maps to UserStatus.REVOKED.
        """
        raw_status = (self.status or "").strip().upper()
        try:
            user_status = UserStatus(raw_status)
        except (ValueError, KeyError):
            user_status = UserStatus.REVOKED

        raw_plants = self.assigned_plants
        if isinstance(raw_plants, (list, tuple, set)):
            normalized_plants = [str(p).strip() for p in raw_plants if isinstance(p, str) and p.strip()]
        else:
            normalized_plants = []

        return UserIdentity(
            user_id=self.user_id,
            tenant_id=self.tenant_id,
            workspace_id=self.workspace_id,
            session_id=self.session_id,
            status=user_status,
            roles=[r.strip().upper() for r in (self.roles or []) if isinstance(r, str) and r.strip()],
            assigned_plants=normalized_plants,
            clearance_level=self.clearance_level
        )


class RequestContext(BaseModel):
    """Per-request correlation envelope pairing a generated UUID with the resolved Identity."""
    request_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    identity: Identity
    timestamp: float = Field(default_factory=time.time)


class AuthenticationProvider(ABC):
    """Strategy interface implemented by DevAuthenticationProvider and JWTAuthenticationProvider."""
    @abstractmethod
    def authenticate_token(self, token: str) -> Identity:
        pass

    @abstractmethod
    def authenticate_request(self, request: Request) -> Identity:
        pass


class DevAuthenticationProvider(AuthenticationProvider):
    """
    Development Authentication Provider.
    For local development, grants operator/manager identity or specialized role identities.
    Supports server-side token profiles and delegates to JWT validation if a JWT token is supplied.
    """
    def authenticate_token(self, token: str) -> Identity:
        if IS_PRODUCTION:
            log_security_event("LOGIN_FAILURE", {"reason": "DevAuthenticationProvider invoked in production"}, severity="CRITICAL")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Development authentication provider is disabled in production.")
        if not token:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication token required.")
        if token == "invalid_token":
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid authentication token.")
        if token == "expired_token":
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication token expired.")

        # Fixed server-authoritative test fixture tokens
        if token == "test_token_tenant_a":
            return Identity(
                user_id="user_tenant_a",
                tenant_id="tenant_A",
                workspace_id="workspace_A",
                session_id="session_A",
                roles=["operator", "manager"],
                assigned_plants=["plant_A"],
                clearance_level=2,
                status="ACTIVE",
                authentication_method="dev_auth",
                is_server_authoritative=True
            )
        if token == "test_token_tenant_b":
            return Identity(
                user_id="user_tenant_b",
                tenant_id="tenant_B",
                workspace_id="workspace_B",
                session_id="session_B",
                roles=["operator", "manager"],
                assigned_plants=["plant_B"],
                clearance_level=2,
                status="ACTIVE",
                authentication_method="dev_auth",
                is_server_authoritative=True
            )

        # Standard dev role profiles (explicit tenant/workspace/status required under fail-closed defaults)
        if token == "operator_token":
            return Identity(
                user_id="op_123",
                tenant_id="tenant_default",
                workspace_id="workspace_default",
                roles=["operator"],
                permissions=["read"],
                assigned_plants=["plant_01"],
                clearance_level=1,
                status="ACTIVE",
                authentication_method="dev_auth",
                is_server_authoritative=False
            )
        if token == "manager_token":
            return Identity(
                user_id="mgr_456",
                tenant_id="tenant_default",
                workspace_id="workspace_default",
                roles=["operator", "manager", "plant_manager"],
                permissions=["read", "write", "execute"],
                clearance_level=2,
                assigned_plants=["plant_01", "plant_mumbai", "*"],
                status="ACTIVE",
                authentication_method="dev_auth",
                is_server_authoritative=False
            )
        if token == "admin_token":
            return Identity(user_id="admin_01", tenant_id="tenant_default", workspace_id="workspace_default", roles=["administrator"], clearance_level=3, assigned_plants=["*"], status="ACTIVE", authentication_method="dev_auth", is_server_authoritative=False)
        if token == "security_token":
            return Identity(user_id="sec_admin_01", tenant_id="tenant_default", workspace_id="workspace_default", roles=["security_admin"], clearance_level=3, assigned_plants=["*"], status="ACTIVE", authentication_method="dev_auth", is_server_authoritative=False)
        if token == "viewer_token":
            return Identity(user_id="view_01", tenant_id="tenant_default", workspace_id="workspace_default", roles=["viewer"], clearance_level=1, assigned_plants=["plant_01"], status="ACTIVE", authentication_method="dev_auth", is_server_authoritative=False)
        if token == "safety_token":
            return Identity(user_id="safety_01", tenant_id="tenant_default", workspace_id="workspace_default", roles=["safety_manager"], clearance_level=2, assigned_plants=["plant_01"], status="ACTIVE", authentication_method="dev_auth", is_server_authoritative=False)

        # If a token has standard 3-part JWT structure, validate it cryptographically
        if token and token.count(".") == 2:
            jwt_provider = JWTAuthenticationProvider()
            return jwt_provider.authenticate_token(token)

        # Unknown tokens fail closed when auth is enabled
        if SAGE_AUTH_ENABLED:
            log_security_event("LOGIN_FAILURE", {"reason": "Unknown development authentication token"}, severity="WARNING")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid authentication token.")

        return Identity(user_id="dev_operator", tenant_id="tenant_default", workspace_id="workspace_default", roles=["operator", "manager"], assigned_plants=["plant_01"], status="ACTIVE", authentication_method="dev_mode", is_server_authoritative=False)

    def authenticate_request(self, request: Request) -> Identity:
        if IS_PRODUCTION:
            log_security_event("LOGIN_FAILURE", {"reason": "DevAuthenticationProvider invoked in production"}, severity="CRITICAL")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Development authentication provider is disabled in production.")
        auth_header = request.headers.get("Authorization")
        if auth_header and auth_header.startswith("Bearer "):
            token = auth_header.split(" ", 1)[1].strip()
            return self.authenticate_token(token)
        if SAGE_AUTH_ENABLED:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication credentials required.")
        return Identity(user_id="dev_operator", tenant_id="tenant_default", workspace_id="workspace_default", roles=["operator", "manager"], assigned_plants=["plant_01"], status="ACTIVE", authentication_method="dev_mode", is_server_authoritative=False)


class JWTAuthenticationProvider(AuthenticationProvider):
    """
    Production JWT / OIDC Authentication Provider.
    Enforces cryptographic signature verification, algorithm allowlists,
    token expiration, audience/issuer checks, and server-authoritative claims.
    """
    def __init__(
        self,
        secret_key: Optional[str] = None,
        algorithms: Optional[List[str]] = None,
        issuer: Optional[str] = None,
        audience: Optional[str] = None,
        session_claim: Optional[str] = None
    ):
        self.secret_key = SAGE_SECRET_KEY if secret_key is None else secret_key
        raw_algs = SAGE_JWT_ALGORITHMS if algorithms is None else algorithms
        raw_algs = raw_algs or ["HS256"]
        if IS_PRODUCTION:
            self.algorithms = [a.strip() for a in raw_algs if a.strip().lower() not in ("none", "rs256")]
            if not self.algorithms:
                self.algorithms = ["HS256"]
        else:
            self.algorithms = [a.strip() for a in raw_algs if a.strip().lower() != "none"]
        self.issuer = SAGE_AUTH_ISSUER if issuer is None else issuer
        self.audience = SAGE_AUTH_AUDIENCE if audience is None else audience
        self.session_claim = session_claim or SAGE_AUTH_SESSION_CLAIM or "session_id"

    def authenticate_token(self, token: str) -> Identity:
        if not token or not isinstance(token, str):
            log_security_event("LOGIN_FAILURE", {"reason": "Missing JWT token"}, severity="WARNING")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication token required.")

        # Cap token length before base64/JSON parsing to prevent oversized-token DoS.
        if len(token) > 8192:
            log_security_event("LOGIN_FAILURE", {"reason": "JWT token exceeds maximum permitted length"}, severity="WARNING")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid authentication token.")

        # Rejection of explicit invalid or expired tokens
        if token in ("invalid_token", "expired_token"):
            log_security_event("LOGIN_FAILURE", {"reason": "Explicit invalid/expired test token rejected"}, severity="WARNING")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired JWT token.")

        # Backward compatibility for existing unit tests running with mock tokens when NOT in production
        if not IS_PRODUCTION and SAGE_AUTH_PROVIDER != "jwt":
            if token == "manager_token":
                return Identity(user_id="prod_mgr", tenant_id="tenant_default", workspace_id="workspace_default", roles=["operator", "manager", "plant_manager"], assigned_plants=["plant_01", "*"], status="ACTIVE", authentication_method="jwt", clearance_level=2, is_server_authoritative=False)
            if token == "operator_token":
                return Identity(user_id="prod_op", tenant_id="tenant_default", workspace_id="workspace_default", roles=["operator"], assigned_plants=["plant_01"], status="ACTIVE", authentication_method="jwt", clearance_level=1, is_server_authoritative=False)
            if token == "admin_token":
                return Identity(user_id="prod_admin", tenant_id="tenant_default", workspace_id="workspace_default", roles=["administrator"], assigned_plants=["*"], status="ACTIVE", authentication_method="jwt", clearance_level=3, is_server_authoritative=False)
            if token == "security_token":
                return Identity(user_id="prod_sec", tenant_id="tenant_default", workspace_id="workspace_default", roles=["security_admin"], assigned_plants=["*"], status="ACTIVE", authentication_method="jwt", clearance_level=3, is_server_authoritative=False)
            if token == "viewer_token":
                return Identity(user_id="prod_view", tenant_id="tenant_default", workspace_id="workspace_default", roles=["viewer"], assigned_plants=["plant_01"], status="ACTIVE", authentication_method="jwt", clearance_level=1, is_server_authoritative=False)

        # Reject empty signing key before decoding
        if not self.secret_key or not self.secret_key.strip():
            log_security_event("LOGIN_FAILURE", {"reason": "JWT signing key not configured"}, severity="CRITICAL")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication provider misconfigured.")

        # Enforce header alg allowlist before signature verification to prevent alg-confusion / 'none' attacks.
        try:
            unverified_header = jwt.get_unverified_header(token)
            alg = unverified_header.get("alg", "").upper()
            if not alg or alg == "NONE" or alg not in [a.upper() for a in self.algorithms]:
                log_security_event("LOGIN_FAILURE", {"reason": f"Prohibited or unsupported JWT algorithm: {alg}"}, severity="WARNING")
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=f"Unsupported or prohibited JWT algorithm: '{alg}'.")
        except jwt.DecodeError as e:
            log_security_event("LOGIN_FAILURE", {"reason": f"Malformed JWT header: {str(e)}"}, severity="WARNING")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Malformed JWT token.")
        except HTTPException:
            raise
        except Exception as e:
            log_security_event("LOGIN_FAILURE", {"reason": f"JWT inspection error: {str(e)}"}, severity="WARNING")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid JWT token header.")

        # Production requires all revocation and anti-replay claims; non-prod keeps legacy test compatibility.
        if IS_PRODUCTION:
            decode_options = {
                "verify_signature": True,
                "verify_exp": True,
                "verify_nbf": True,
                "verify_iat": True,
                "verify_iss": True,
                "verify_aud": True,
                "require": ["exp", "nbf", "iat", "iss", "aud", "sub", "jti"]
            }
        else:
            decode_options = {
                "verify_signature": True,
                "verify_exp": True,
                "verify_nbf": True,
                "require": ["exp", "sub"]
            }

        # Cap clock-skew leeway at 30s regardless of env misconfiguration so expired tokens stay tightly bounded.
        leeway_seconds = max(0, min(int(SAGE_JWT_LEEWAY_SECONDS), 30))
        try:
            payload = jwt.decode(
                token,
                self.secret_key,
                algorithms=self.algorithms,
                issuer=self.issuer if self.issuer else None,
                audience=self.audience if self.audience else None,
                leeway=leeway_seconds,
                options=decode_options
            )
        except jwt.ExpiredSignatureError:
            log_security_event("LOGIN_FAILURE", {"reason": "JWT token has expired"}, severity="WARNING")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="JWT token has expired.")
        except jwt.InvalidAlgorithmError as alg_err:
            log_security_event("LOGIN_FAILURE", {"reason": f"Invalid algorithm: {str(alg_err)}"}, severity="WARNING")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid JWT algorithm.")
        except jwt.InvalidSignatureError:
            log_security_event("LOGIN_FAILURE", {"reason": "Cryptographic signature verification failed"}, severity="WARNING")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid JWT signature.")
        except jwt.InvalidIssuerError:
            log_security_event("LOGIN_FAILURE", {"reason": "JWT issuer mismatch"}, severity="WARNING")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid JWT issuer.")
        except jwt.InvalidAudienceError:
            log_security_event("LOGIN_FAILURE", {"reason": "JWT audience mismatch"}, severity="WARNING")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid JWT audience.")
        except jwt.DecodeError as decode_err:
            log_security_event("LOGIN_FAILURE", {"reason": f"JWT decode error: {str(decode_err)}"}, severity="WARNING")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or malformed JWT token.")
        except Exception as e:
            log_security_event("LOGIN_FAILURE", {"reason": f"JWT validation failed: {str(e)}"}, severity="WARNING")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="JWT authentication failed.")

        user_id = payload.get("sub")
        if not user_id or not isinstance(user_id, str) or not user_id.strip():
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing or invalid required 'sub' claim in JWT.")
        user_id = user_id.strip()

        # Enforce tenant_id and workspace_id presence in production; empty strings fail closed downstream in RBAC.
        tenant_id_val = payload.get("tenant_id")
        if tenant_id_val is not None:
            if not isinstance(tenant_id_val, str) or not tenant_id_val.strip():
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Malformed 'tenant_id' claim in JWT token.")
            tenant_id = tenant_id_val.strip()
        elif IS_PRODUCTION:
            log_security_event("LOGIN_FAILURE", {"reason": "Missing required tenant_id claim in production JWT"}, severity="WARNING")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing required 'tenant_id' claim in JWT.")
        else:
            tenant_id = ""

        workspace_id_val = payload.get("workspace_id")
        if workspace_id_val is not None:
            if not isinstance(workspace_id_val, str) or not workspace_id_val.strip():
                log_security_event("LOGIN_FAILURE", {"reason": "Malformed workspace_id claim in JWT"}, severity="WARNING")
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Malformed 'workspace_id' claim in JWT token.")
            workspace_id = workspace_id_val.strip()
        elif IS_PRODUCTION:
            log_security_event("LOGIN_FAILURE", {"reason": "Missing required workspace_id claim in production JWT"}, severity="WARNING")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing required 'workspace_id' claim in JWT.")
        else:
            workspace_id = ""

        # Extract & validate jti, iat, exp (mandatory in production)
        raw_jti = payload.get("jti")
        if raw_jti is not None:
            try:
                jti_val = validate_jti(raw_jti)
            except ValueError:
                log_security_event("LOGIN_FAILURE", {"reason": "Malformed jti claim in JWT"}, severity="WARNING")
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Malformed 'jti' claim in JWT token.")
        elif IS_PRODUCTION:
            log_security_event("LOGIN_FAILURE", {"reason": "Missing required jti claim in production JWT"}, severity="WARNING")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing required 'jti' claim in JWT.")
        else:
            jti_val = None

        raw_iat = payload.get("iat")
        raw_exp = payload.get("exp")
        token_iat = int(raw_iat) if isinstance(raw_iat, (int, float)) and not isinstance(raw_iat, bool) else None
        token_exp = int(raw_exp) if isinstance(raw_exp, (int, float)) and not isinstance(raw_exp, bool) else None
        if IS_PRODUCTION:
            if token_iat is None or token_exp is None:
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing valid 'iat' or 'exp' claim in JWT.")
            if (token_exp - token_iat) > int(SAGE_JWT_MAX_TTL_SECONDS):
                log_security_event("LOGIN_FAILURE", {"reason": "JWT lifetime exceeds SAGE_JWT_MAX_TTL_SECONDS"}, severity="WARNING")
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="JWT lifetime exceeds maximum allowed TTL.")

        # Security Hardening: Session derived strictly from configured claim name,
        # with fallback to OIDC 'sid' claim when default claim ('session_id') is used.
        session_id_val = payload.get(self.session_claim)
        if session_id_val is None and self.session_claim == "session_id":
            session_id_val = payload.get("sid")
        if session_id_val is not None:
            if not isinstance(session_id_val, str) or not session_id_val.strip():
                log_security_event("LOGIN_FAILURE", {"reason": "Malformed session claim in JWT"}, severity="WARNING")
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Malformed session claim in JWT token.")
            session_id = session_id_val.strip()
        elif IS_PRODUCTION:
            log_security_event("LOGIN_FAILURE", {"reason": "Missing required session claim in production JWT"}, severity="WARNING")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="MISSING_SESSION: Session claim required in production JWT.")
        else:
            session_id = None

        roles_val = payload.get("roles")
        if roles_val is not None:
            if isinstance(roles_val, str):
                if not roles_val.strip():
                    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Malformed 'roles' claim in JWT token.")
                roles = [roles_val.strip()]
            elif isinstance(roles_val, list):
                if not all(isinstance(r, str) and r.strip() for r in roles_val):
                    log_security_event("LOGIN_FAILURE", {"reason": "Malformed roles claim in JWT (invalid element)"}, severity="WARNING")
                    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Malformed 'roles' claim in JWT token.")
                roles = [r.strip() for r in roles_val]
            else:
                log_security_event("LOGIN_FAILURE", {"reason": "Malformed roles claim in JWT (not a list or string)"}, severity="WARNING")
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Malformed 'roles' claim in JWT token.")
        else:
            # Fail closed: missing roles grants NO default operational/admin role
            roles = []

        clearance_val = payload.get("clearance_level")
        if clearance_val is not None:
            if isinstance(clearance_val, bool) or not isinstance(clearance_val, int):
                log_security_event("LOGIN_FAILURE", {"reason": "Malformed clearance_level claim in JWT"}, severity="WARNING")
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Malformed 'clearance_level' claim in JWT token.")
            clearance_level = clearance_val
        else:
            clearance_level = 1

        plants_val = payload.get("assigned_plants")
        if plants_val is not None:
            if isinstance(plants_val, str):
                if not plants_val.strip():
                    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Malformed 'assigned_plants' claim in JWT token.")
                assigned_plants = [plants_val.strip()]
            elif isinstance(plants_val, list):
                if not all(isinstance(p, str) and p.strip() for p in plants_val):
                    log_security_event("LOGIN_FAILURE", {"reason": "Malformed assigned_plants claim in JWT (invalid element)"}, severity="WARNING")
                    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Malformed 'assigned_plants' claim in JWT token.")
                assigned_plants = [p.strip() for p in plants_val]
            else:
                log_security_event("LOGIN_FAILURE", {"reason": "Malformed assigned_plants claim in JWT (not a list or string)"}, severity="WARNING")
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Malformed 'assigned_plants' claim in JWT token.")
        else:
            # Fail closed: missing assigned_plants grants NO plant access (never defaults to plant_01 or '*')
            assigned_plants = []

        # Reject inactive/suspended/revoked account status claims early (only ACTIVE tokens proceed).
        raw_status = payload.get("status")
        if raw_status is not None:
            if not isinstance(raw_status, str) or not raw_status.strip():
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Malformed 'status' claim in JWT token.")
            status_val = raw_status.strip().upper()
            try:
                parsed_status = UserStatus(status_val)
            except ValueError:
                log_security_event("LOGIN_FAILURE", {"reason": f"Unrecognized status claim '{status_val}' in JWT"}, severity="WARNING")
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid 'status' claim in JWT token.")
            if parsed_status != UserStatus.ACTIVE:
                log_security_event("LOGIN_FAILURE", {"reason": f"Inactive user status '{status_val}' rejected"}, severity="WARNING")
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"User account is '{status_val}'. Only ACTIVE accounts are permitted.")
        else:
            status_val = "ACTIVE"

        return Identity(
            user_id=user_id,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            session_id=session_id,
            jti=jti_val,
            token_iat=token_iat,
            token_exp=token_exp,
            roles=roles,
            permissions=[],
            clearance_level=clearance_level,
            assigned_plants=assigned_plants,
            status=status_val,
            authentication_method="jwt",
            is_server_authoritative=True
        )

    def authenticate_request(self, request: Request) -> Identity:
        auth_header = request.headers.get("Authorization")
        if auth_header and auth_header.startswith("Bearer "):
            token = auth_header.split(" ", 1)[1].strip()
            return self.authenticate_token(token)
        cookies = getattr(request, "cookies", {}) or {}
        cookie_token = cookies.get(ACCESS_COOKIE_NAME)
        if cookie_token:
            return self.authenticate_token(cookie_token)
        log_security_event("LOGIN_FAILURE", {"reason": "Missing Authorization header or session cookie"}, severity="WARNING")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication credentials required.")


# Factory to get active authentication provider
def get_auth_provider() -> AuthenticationProvider:
    if SAGE_AUTH_PROVIDER == "jwt" or IS_PRODUCTION:
        return JWTAuthenticationProvider()
    return DevAuthenticationProvider()


def _enforce_persistent_revocation(identity: Identity, bypass_cache: bool = False) -> Identity:
    """Enforces persistent server-side JWT/session revocation and authoritative membership state."""
    if not identity.jti or not identity.session_id or identity.token_iat is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "MISSING_REQUIRED_SESSION_CLAIMS", "message": "jti, session_id, and iat claims are required."},
        )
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
        log_security_event(
            "AUTH_REVOCATION_STORE_UNAVAILABLE",
            {"user_id": identity.user_id, "tenant_id": identity.tenant_id, "session_id": identity.session_id},
            severity="CRITICAL",
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            headers={"Retry-After": "5"},
            detail={"code": "AUTH_REVOCATION_STORE_UNAVAILABLE", "message": "Authentication verification service temporarily unavailable."},
        )

    if not res.allowed:
        code_val = res.reason.value
        log_security_event(
            "AUTHENTICATION_FAILED",
            {"user_id": identity.user_id, "tenant_id": identity.tenant_id, "session_id": identity.session_id, "reason": code_val},
            severity="WARNING",
        )
        # Map revocation-store denials: account/membership problems -> 403, token/session invalidation -> 401.
        if res.reason in (
            AuthAccessReason.USER_NOT_ACTIVE,
            AuthAccessReason.USER_NOT_FOUND,
            AuthAccessReason.MEMBERSHIP_NOT_FOUND,
            AuthAccessReason.MEMBERSHIP_NOT_ACTIVE,
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"code": code_val, "message": f"Access denied: {code_val}."},
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": code_val, "message": f"Authentication rejected: {code_val}."},
        )

    # Server-authoritative override: never allow JWT claims to elevate status/roles/plants/clearance
    identity.status = "ACTIVE"
    identity.roles = list(res.roles)
    identity.assigned_plants = list(res.assigned_plants)
    identity.clearance_level = int(res.clearance_level)
    return identity


# FastAPI dependency: prefers Authorization Bearer header, falls back to access cookie (requiring CSRF on unsafe verbs).
def get_current_identity(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Security(security_scheme)
) -> Identity:
    """FastAPI Dependency: Authenticates request and returns server-authoritative Identity."""
    provider = get_auth_provider()
    used_cookie = False

    if credentials and isinstance(credentials, HTTPAuthorizationCredentials):
        identity = provider.authenticate_token(credentials.credentials)
    elif not SAGE_AUTH_ENABLED and not IS_PRODUCTION and not request.headers.get("Authorization"):
        identity = Identity(
            user_id="dev_user",
            tenant_id="tenant_default",
            workspace_id="workspace_default",
            roles=["operator", "manager"],
            assigned_plants=["plant_01"],
            status="ACTIVE",
            authentication_method="dev_mode",
            is_server_authoritative=False
        )
    else:
        auth_header = request.headers.get("Authorization")
        cookies = getattr(request, "cookies", {}) or {}
        if (not auth_header or not auth_header.startswith("Bearer ")) and cookies.get(ACCESS_COOKIE_NAME):
            used_cookie = True
        identity = provider.authenticate_request(request)

    # Browser cookie-authenticated unsafe requests require CSRF double-submit header
    if used_cookie:
        method = str(getattr(request, "method", "GET")).upper()
        if method in ("POST", "PUT", "PATCH", "DELETE"):
            cookies = getattr(request, "cookies", {}) or {}
            if not verify_csrf_double_submit(cookies.get(CSRF_COOKIE_NAME), request.headers.get(CSRF_HEADER_NAME)):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={"code": "CSRF_VALIDATION_FAILED", "message": "Missing or invalid CSRF token."},
                )

    # CRITICAL SECURITY INVARIANT:
    # Client headers (X-Clearance-Level, X-Assigned-Plants) must NEVER escalate privileges.
    if IS_PRODUCTION or identity.is_server_authoritative:
        if IS_PRODUCTION and identity.authentication_method == "jwt":
            identity = _enforce_persistent_revocation(identity, bypass_cache=False)
        return identity

    # In development/test mode ONLY, allow session and tenant continuity for unbound generic dev tokens
    session_hdr = request.headers.get("X-Session-ID") or request.headers.get("x-session-id")
    if session_hdr:
        identity.session_id = session_hdr
    else:
        identity.session_id = None

    tenant_hdr = request.headers.get("X-Tenant-ID") or request.headers.get("x-tenant-id")
    if tenant_hdr:
        identity.tenant_id = tenant_hdr

    workspace_hdr = request.headers.get("X-Workspace-ID") or request.headers.get("x-workspace-id")
    if workspace_hdr:
        identity.workspace_id = workspace_hdr

    return identity



def require_role(required_role: str):
    """FastAPI Dependency Factory: Enforces legacy role authorization check with active-status and scope guards."""
    def role_checker(identity: Identity = Depends(get_current_identity)) -> Identity:
        if (identity.status or "").strip().upper() != "ACTIVE":
            log_security_event(
                "AUTHORIZATION_FAILURE",
                {"user_id": identity.user_id, "reason": f"Inactive status '{identity.status}'", "required_role": required_role},
                severity="WARNING"
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Account is not ACTIVE."
            )
        if not identity.tenant_id or not identity.tenant_id.strip() or not identity.workspace_id or not identity.workspace_id.strip():
            log_security_event(
                "AUTHORIZATION_FAILURE",
                {"user_id": identity.user_id, "reason": "Missing tenant or workspace scope", "required_role": required_role},
                severity="WARNING"
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Authoritative tenant and workspace scope required."
            )
        # Check if role matches directly or through upper/lowercase
        user_roles = [r.upper() for r in identity.roles]
        if required_role.upper() not in user_roles and required_role.lower() not in [r.lower() for r in identity.roles]:
            log_security_event(
                "AUTHORIZATION_FAILURE",
                {"user_id": identity.user_id, "required_role": required_role, "current_roles": identity.roles},
                severity="WARNING"
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Role clearance '{required_role.upper()}' is required for this operation."
            )
        return identity
    return role_checker


def require_permission(required_permission: str):
    """
    FastAPI Dependency Factory: Enforces deterministic RBAC + ABAC authorization.
    Evaluates scope, assigned plants, clearance, and acyclic role permissions.
    """
    def permission_checker(
        request: Request,
        identity: Identity = Depends(get_current_identity)
    ) -> Identity:
        # Sensitive / mutating permissions always bypass L1 cache against the primary DB
        if IS_PRODUCTION and identity.authentication_method == "jwt" and required_permission.strip().lower() in SENSITIVE_PERMISSIONS:
            identity = _enforce_persistent_revocation(identity, bypass_cache=True)

        # Target plant if specified in request headers (cannot be wildcard '*')
        raw_plant_id = request.headers.get("X-Plant-ID") or request.headers.get("x-plant-id")
        plant_id = raw_plant_id.strip() if isinstance(raw_plant_id, str) and raw_plant_id.strip() else None
        if plant_id == "*":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"error": "FORBIDDEN", "reason_code": AuthzReasonCode.PLANT_SCOPE_DENIED.value, "message": "Wildcard plant header is prohibited."}
            )
        
        scope = AuthorizationScope(
            tenant_id=identity.tenant_id,
            workspace_id=identity.workspace_id,
            session_id=identity.session_id,
            plant_id=plant_id
        )

        user_ident = identity.to_user_identity()
        ctx = AuthorizationContext(
            identity=user_ident,
            required_permission=required_permission,
            scope=scope
        )

        decision = authorization_service.evaluate(ctx)

        if decision.effect == AuthzDecisionEffect.DENY:
            log_security_event(
                "AUTHORIZATION_FAILURE",
                {
                    "user_id": identity.user_id,
                    "required_permission": required_permission,
                    "reason_code": decision.reason_code.value,
                    "reason": decision.reason,
                    "decision_hash": decision.decision_hash
                },
                severity="WARNING"
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error": "FORBIDDEN",
                    "reason_code": decision.reason_code.value,
                    "message": decision.reason,
                    "required_permission": required_permission,
                    "decision_hash": decision.decision_hash
                }
            )

        return identity

    return permission_checker


def get_authorized_plants(identity: Identity) -> Tuple[bool, List[str]]:
    """Returns (has_explicit_wildcard, sorted_explicit_plant_ids).

    Strictly fail-closed: missing, None, or empty assigned_plants yields (False, []).
    """
    raw = getattr(identity, "assigned_plants", None)
    if not isinstance(raw, (list, tuple, set)):
        return False, []
    cleaned = [p.strip() for p in raw if isinstance(p, str) and p.strip()]
    if "*" in cleaned:
        return True, []
    return False, sorted(set(cleaned))


def is_plant_authorized(identity: Identity, plant_id: Optional[str]) -> bool:
    """Validates a requested target plant against an identity's explicit assignments.

    - Empty/missing target plant -> False.
    - Wildcard target '*' -> False (callers cannot request global scope).
    - Empty/missing assigned_plants -> False (never defaults to wildcard).
    - Explicit '*' in assigned_plants -> True.
    """
    if plant_id is None or not str(plant_id).strip():
        return False
    target = str(plant_id).strip()
    if target == "*":
        return False
    has_wildcard, plants = get_authorized_plants(identity)
    if has_wildcard:
        return True
    return bool(plants) and target in plants


def verify_production_boot_guards() -> None:
    """
    Production Startup Boot Guard.
    Refuses to boot in production unless all production auth & security invariants are satisfied
    in this deterministic validation order:
    1. Auth is enabled (SAGE_AUTH_ENABLED is True)
    2. Auth provider is JWT (SAGE_AUTH_PROVIDER == "jwt")
    3. SAGE_SECRET_KEY is configured non-empty, not the default dev literal, and >= 32 bytes
    4. SAGE_AUTH_ISSUER and SAGE_AUTH_AUDIENCE are non-empty
    5. SAGE_JWT_ALGORITHMS is non-empty and HS256 only ("none" and RS256 explicitly rejected)
    6. SAGE_DEBUG is False
    7. SAGE_ALLOWED_ORIGINS contains no wildcard "*"
    8. Active provider is JWTAuthenticationProvider and rejects all DEV_MOCK_TOKENS
    9. SAGE_AUTH_REVOCATION_DB_URL is non-empty (and PostgreSQL in cluster mode)
    10. Cache TTL, JWT leeway, clock-skew grace, and max JWT TTL bounds hold
    11. Persistent auth revocation store is reachable and schema matches LATEST_AUTH_SCHEMA_VERSION
    In non-production (development/test), issues a clear startup warning.
    """
    if not IS_PRODUCTION:
        print(f" [Server Startup] WARNING: Running in non-production environment: SAGE_ENV='{SAGE_ENV}'. Security guards relaxed for development/testing only.")
        return

    # 1. Auth enabled
    if not SAGE_AUTH_ENABLED:
        raise RuntimeError("Production boot guard failed: SAGE_AUTH_ENABLED must be True in production.")

    # 2. Provider is JWT
    if SAGE_AUTH_PROVIDER != "jwt":
        raise RuntimeError("Production boot guard failed: SAGE_AUTH_PROVIDER must be 'jwt' in production.")

    # 3. Effective signing key is configured non-empty, not the default literal, and >= 32 bytes
    default_dev_key = "sagecommand_default_dev_secret_key_change_in_production"
    if not SAGE_SECRET_KEY or not SAGE_SECRET_KEY.strip() or SAGE_SECRET_KEY == default_dev_key:
        raise RuntimeError("Production boot guard failed: SAGE_SECRET_KEY must be configured non-empty and cannot use the default dev literal in production.")
    if len(SAGE_SECRET_KEY.encode("utf-8")) < 32:
        raise RuntimeError("Production boot guard failed: SAGE_SECRET_KEY must be at least 32 bytes in production.")

    # 4. Issuer and Audience set
    if not SAGE_AUTH_ISSUER or not SAGE_AUTH_ISSUER.strip():
        raise RuntimeError("Production boot guard failed: SAGE_AUTH_ISSUER must be configured non-empty in production.")
    if not SAGE_AUTH_AUDIENCE or not SAGE_AUTH_AUDIENCE.strip():
        raise RuntimeError("Production boot guard failed: SAGE_AUTH_AUDIENCE must be configured non-empty in production.")

    # 5. Production algorithms: HS256 only, "none" and RS256 rejected explicitly (never silently rewritten)
    if not SAGE_JWT_ALGORITHMS:
        raise RuntimeError("Production boot guard failed: SAGE_JWT_ALGORITHMS must be non-empty in production.")
    for alg in SAGE_JWT_ALGORITHMS:
        if alg.lower() == "none":
            raise RuntimeError("Production boot guard failed: Algorithm 'none' is never allowed.")
        if alg != "HS256":
            raise RuntimeError(f"Production boot guard failed: Unsupported production algorithm '{alg}'. Production algorithms: HS256 only (RS256 deferred until JWKS).")

    # 6. Debug mode forbidden in production
    if SAGE_DEBUG:
        raise RuntimeError("Production boot guard failed: SAGE_DEBUG must be False in production.")

    # 7. Wildcard CORS origins forbidden in production
    if any(o.strip() == "*" for o in (SAGE_ALLOWED_ORIGINS or [])):
        raise RuntimeError("Production boot guard failed: Wildcard '*' in SAGE_ALLOWED_ORIGINS is prohibited in production.")

    # 8. DEV_MOCK_TOKENS are unreachable
    provider = get_auth_provider()
    if not isinstance(provider, JWTAuthenticationProvider):
        raise RuntimeError(f"Production boot guard failed: Active auth provider {type(provider).__name__} is not JWTAuthenticationProvider.")

    for mock_tok in DEV_MOCK_TOKENS:
        try:
            provider.authenticate_token(mock_tok)
            raise RuntimeError(f"Production boot guard failed: DEV_MOCK_TOKEN '{mock_tok}' is reachable in production.")
        except HTTPException:
            pass  # Expected rejection

    # 9. Persistent revocation store configuration (PostgreSQL mandatory in cluster mode)
    if not SAGE_AUTH_REVOCATION_DB_URL or not SAGE_AUTH_REVOCATION_DB_URL.strip():
        raise RuntimeError("Production boot guard failed: SAGE_AUTH_REVOCATION_DB_URL must be configured non-empty in production.")
    if SAGE_AUTH_CLUSTER_MODE and not SAGE_AUTH_REVOCATION_DB_URL.startswith(("postgresql", "postgres://")):
        raise RuntimeError("Production boot guard failed: PostgreSQL is required for SAGE_AUTH_REVOCATION_DB_URL when SAGE_AUTH_CLUSTER_MODE is enabled.")

    # 10. Bounded cache, leeway, grace period, and max JWT TTL invariants
    if SAGE_AUTH_CACHE_TTL_SECONDS < 0 or SAGE_AUTH_CACHE_TTL_SECONDS > 5:
        raise RuntimeError("Production boot guard failed: SAGE_AUTH_CACHE_TTL_SECONDS must be between 0 and 5.")
    if SAGE_JWT_LEEWAY_SECONDS < 0 or SAGE_JWT_LEEWAY_SECONDS > 30:
        raise RuntimeError("Production boot guard failed: SAGE_JWT_LEEWAY_SECONDS must be between 0 and 30.")
    if SAGE_AUTH_CLOCK_SKEW_GRACE_SECONDS < max(60, 2 * SAGE_JWT_LEEWAY_SECONDS):
        raise RuntimeError("Production boot guard failed: SAGE_AUTH_CLOCK_SKEW_GRACE_SECONDS must be >= max(60, 2 * SAGE_JWT_LEEWAY_SECONDS).")
    if SAGE_JWT_MAX_TTL_SECONDS < 60 or SAGE_JWT_MAX_TTL_SECONDS > 3600:
        raise RuntimeError("Production boot guard failed: SAGE_JWT_MAX_TTL_SECONDS must be between 60 and 3600.")

    # 11. Persistent revocation store reachability and schema version match
    if not auth_session_service.ping():
        raise RuntimeError("Production boot guard failed: Persistent auth revocation store is unreachable.")
    applied_ver = auth_session_service.get_schema_version()
    if applied_ver != LATEST_AUTH_SCHEMA_VERSION:
        raise RuntimeError(
            f"Production boot guard failed: Auth revocation schema version '{applied_ver}' != expected '{LATEST_AUTH_SCHEMA_VERSION}'."
        )

