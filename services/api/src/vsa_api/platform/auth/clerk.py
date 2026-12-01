"""Clerk JWT verification via JWKS (RS256).

Manual JWKS verification (PyJWT) rather than the Clerk SDK: fewer moving parts,
offline-testable with a self-signed key, and no network dependency in the hot
path beyond the cached JWKS fetch.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any

import httpx
import jwt
from jwt import PyJWKClient

from vsa_api.config import get_settings
from vsa_api.platform.tls import system_ssl_context


class AuthError(Exception):
    """Raised when a token is missing, malformed, or fails verification."""


# Tolerated clock difference between Clerk (the issuer) and this host, applied to
# iat/nbf/exp. Clerk session tokens live ~60 s and Clerk stamps ``iat`` from its
# own clock, so a freshly minted token can look "issued in the future" here by a
# fraction of a second. Matches the 5 s default of Clerk's own backend SDKs; the
# signature, issuer and required claims are still fully verified.
CLOCK_SKEW_LEEWAY_S = 5


@lru_cache
def _jwk_client() -> PyJWKClient:
    return PyJWKClient(get_settings().clerk_jwks_url)


_CLERK_API = "https://api.clerk.com/v1"
_CLERK_API_TIMEOUT_S = 3.0


async def _clerk_get(path: str) -> dict[str, Any] | None:
    """GET from Clerk's Backend API; ``None`` on any failure (best-effort backstop)."""
    secret = get_settings().clerk_secret_key.get_secret_value()
    if not secret:
        return None
    try:
        async with httpx.AsyncClient(
            timeout=_CLERK_API_TIMEOUT_S, verify=system_ssl_context()
        ) as client:
            response = await client.get(
                f"{_CLERK_API}{path}", headers={"Authorization": f"Bearer {secret}"}
            )
        if response.status_code != 200:
            return None
        data = response.json()
    except (httpx.HTTPError, ValueError):
        return None
    # Only a JSON object is a usable Clerk resource; anything else is a failure.
    return data if isinstance(data, dict) else None


async def fetch_user_profile(clerk_user_id: str) -> tuple[str, str | None] | None:
    """Return ``(primary_email, display_name)`` for a Clerk user, or ``None``.

    Session tokens carry no email, and webhooks cannot reach a local machine, so
    the lazy-upsert backstop asks Clerk directly when we have no email yet.
    """
    data = await _clerk_get(f"/users/{clerk_user_id}")
    if not data:
        return None
    emails = data.get("email_addresses") or []
    primary = next(
        (e for e in emails if e.get("id") == data.get("primary_email_address_id")),
        emails[0] if emails else {},
    )
    name = " ".join(p for p in (data.get("first_name"), data.get("last_name")) if p) or None
    return primary.get("email_address", ""), name


async def fetch_org_name(clerk_org_id: str) -> str | None:
    data = await _clerk_get(f"/organizations/{clerk_org_id}")
    return (data or {}).get("name") or None


def verify_token(token: str) -> dict[str, Any]:
    """Verify a Clerk session JWT and return its claims."""
    settings = get_settings()
    try:
        signing_key = _jwk_client().get_signing_key_from_jwt(token).key
        return jwt.decode(
            token,
            signing_key,
            algorithms=["RS256"],
            issuer=settings.clerk_issuer or None,
            leeway=CLOCK_SKEW_LEEWAY_S,
            options={"verify_aud": False, "require": ["exp", "sub"]},
        )
    except Exception as exc:
        raise AuthError(str(exc)) from exc
