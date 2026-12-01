"""FastAPI auth dependencies.

Extracts and verifies the bearer token, exposing a ``Principal`` (Clerk user +
optional org context) that route handlers depend on.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Annotated, Any

import structlog
from fastapi import Depends, Header
from sqlalchemy import text

from vsa_api.platform.auth.clerk import AuthError, verify_token
from vsa_api.platform.db.engine import get_sessionmaker
from vsa_api.platform.errors import DomainError, ForbiddenError

log = structlog.get_logger(__name__)


class UnauthorizedError(DomainError):
    status_code = 401
    title = "Unauthorized"


@dataclass(frozen=True)
class Principal:
    user_id: str
    org_id: str | None
    org_role: str | None
    claims: dict[str, Any]


async def require_principal(
    authorization: Annotated[str | None, Header()] = None,
) -> Principal:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise UnauthorizedError("Missing bearer token.")

    token = authorization.split(" ", 1)[1].strip()
    try:
        claims = verify_token(token)
    except AuthError as exc:
        # Record WHY (the verifier's error class) so 401s are diagnosable; never
        # log the token or its claims.
        cause = type(exc.__cause__).__name__ if exc.__cause__ else "AuthError"
        log.warning("auth.token_rejected", reason=cause)
        raise UnauthorizedError("Invalid or expired token.") from exc

    # Clerk's v2 session tokens nest the active org under ``o`` ({id, rol, slg});
    # v1/custom templates use flat org_id/org_role/org_slug. Accept both.
    org_claim = claims.get("o")
    if isinstance(org_claim, dict):
        if org_claim.get("slg"):
            claims.setdefault("org_slug", org_claim["slg"])
        if org_claim.get("id"):
            claims.setdefault("org_id", org_claim["id"])
        if org_claim.get("rol"):
            claims.setdefault("org_role", org_claim["rol"])

    return Principal(
        user_id=claims["sub"],
        org_id=claims.get("org_id"),
        org_role=claims.get("org_role"),
        claims=claims,
    )


async def require_org_id(
    principal: Annotated[Principal, Depends(require_principal)],
) -> uuid.UUID:
    """Resolve the caller's active org to our internal UUID (raw SQL keeps
    platform free of any modules import)."""
    slug = principal.claims.get("org_slug")
    if not slug:
        raise ForbiddenError("No active organization in the session token.")
    async with get_sessionmaker()() as session:
        org_id: uuid.UUID | None = await session.scalar(
            text("SELECT id FROM org WHERE slug = :slug"), {"slug": slug}
        )
    if org_id is None:
        raise ForbiddenError("Organization is not provisioned yet; call /v1/me first.")
    return org_id
