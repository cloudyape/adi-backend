"""Who is calling, and what their role may do. Two roles: admin (everything) and worker (their own quotes only).

Mirrors the dashboard's MSAL setup: the browser signs in with Azure AD B2C and sends the access token; the roles
come from a claim in it (extension_groups by default). In local mode there is no sign-in and the dashboard says
which role to act as, for development on one machine.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache

from fastapi import HTTPException, Request

from app.config import get_settings

ADMIN, WORKER = "admin", "worker"


@dataclass(frozen=True)
class User:
    id: str
    email: str | None
    name: str | None
    role: str  # admin | worker

    @property
    def is_admin(self) -> bool:
        return self.role == ADMIN

    @property
    def label(self) -> str:
        return self.name or self.email or self.id


# What a worker may call (method, path). Everything else is admin-only. Ownership of a quote is checked in the
# endpoints themselves: a worker only ever sees the quotes they uploaded.
WORKER_ALLOWED = [
    ("GET", r"/api/health"), ("GET", r"/api/me"), ("GET", r"/api/config"), ("GET", r"/api/settings"),
    ("GET", r"/api/documents"), ("GET", r"/api/documents/\d+"), ("GET", r"/api/documents/\d+/file"),
    ("POST", r"/api/documents/upload"), ("POST", r"/api/documents/\d+/review"), ("POST", r"/api/documents/\d+/reprocess"),
    ("GET", r"/api/export/all-data(?:\.xlsx)?"),  # their own quotes only (checked in the endpoint)
]
OPEN = {"/api/health"}


def worker_may(method: str, path: str) -> bool:
    return any(m == method and re.fullmatch(p, path) for m, p in WORKER_ALLOWED)


@lru_cache
def _jwks(url: str):
    import jwt

    return jwt.PyJWKClient(url, cache_keys=True)


def _roles(claims: dict, claim: str) -> list[str]:
    value = claims.get(claim)
    if value is None:  # the claim name differs between B2C setups: take any groups / roles claim
        key = next((k for k in claims if "groups" in k.lower() or "roles" in k.lower()), None)
        value = claims.get(key) if key else None
    if isinstance(value, str):
        value = [v for v in re.split(r"[,\s]+", value) if v]
    return [str(v).strip().lower() for v in value or []]


def user_from_claims(claims: dict) -> User:
    s = get_settings()
    roles = _roles(claims, s.auth_roles_claim)
    if s.auth_admin_role.lower() in roles:
        role = ADMIN
    elif s.auth_worker_role.lower() in roles:
        role = WORKER
    else:
        raise HTTPException(403, "your account has no worker or admin role")
    emails = claims.get("emails")
    email = (emails[0] if isinstance(emails, list) and emails else None) or claims.get("email") \
        or claims.get("preferred_username")
    name = claims.get("name") or " ".join(x for x in (claims.get("given_name"), claims.get("family_name")) if x) or None
    uid = claims.get("oid") or claims.get("sub")
    if not uid:
        raise HTTPException(401, "token has no user id")
    return User(id=str(uid), email=email, name=name, role=role)


def _verify(token: str) -> dict:
    import jwt

    s = get_settings()
    if not s.auth_jwks_url:
        raise HTTPException(500, "sign-in is not configured (ADI_AUTH_JWKS_URL)")
    audience = [a.strip() for a in (s.auth_audience or "").split(",") if a.strip()] or None
    try:
        key = _jwks(s.auth_jwks_url).get_signing_key_from_jwt(token).key
        return jwt.decode(token, key, algorithms=["RS256"], audience=audience, issuer=s.auth_issuer or None,
                          options={"verify_aud": bool(audience), "verify_iss": bool(s.auth_issuer)})
    except jwt.PyJWTError as exc:
        raise HTTPException(401, f"invalid sign-in token: {exc}") from exc


def _local_user(request: Request) -> User:
    # the role from .env (ADI_AUTH_LOCAL_ROLE); tests may act as another user with X-Dev-Role / X-Dev-User
    role = (request.headers.get("x-dev-role") or get_settings().auth_local_role or ADMIN).strip().lower()
    role = WORKER if role == "dealer" else role  # the role's old name, still in older .env files
    if role not in (ADMIN, WORKER):
        raise HTTPException(403, "unknown role")
    email = (request.headers.get("x-dev-user") or f"{role}@local").strip()[:320]
    return User(id=f"local:{email.lower()}", email=email, name=request.headers.get("x-dev-name") or None, role=role)


def authenticate(request: Request) -> User | None:
    """FastAPI dependency on every route: resolve the caller, then apply the role's access list."""
    path = request.url.path
    if path in OPEN or not path.startswith("/api"):
        return None
    if get_settings().auth_mode.lower() == "local":
        user = _local_user(request)
    else:
        header = request.headers.get("authorization") or ""
        if not header.lower().startswith("bearer "):
            raise HTTPException(401, "sign in first")
        user = user_from_claims(_verify(header[7:].strip()))
    if not user.is_admin and not worker_may(request.method, path):
        raise HTTPException(403, "workers can't do this")
    request.state.user = user
    return user


def current_user(request: Request) -> User:
    user = getattr(request.state, "user", None)
    if user is None:
        raise HTTPException(401, "sign in first")
    return user
