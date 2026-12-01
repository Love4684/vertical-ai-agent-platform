"""Per-user rate limits (FREEZE §10) and RateLimit-* response headers."""

from __future__ import annotations

from httpx import ASGITransport, AsyncClient
from vsa_api.main import app
from vsa_api.platform import ratelimit


async def test_rate_limit_headers_and_429(make_org, auth_headers, monkeypatch):
    await make_org(slug="rl-org")
    h = auth_headers("rl-org")
    monkeypatch.setattr(ratelimit, "READ_LIMIT_PER_MINUTE", 3)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first = await client.get("/v1/agents", headers=h)
        assert first.status_code == 200
        assert first.headers["RateLimit-Limit"] == "3"
        assert first.headers["RateLimit-Remaining"] == "2"
        assert int(first.headers["RateLimit-Reset"]) > 0

        await client.get("/v1/agents", headers=h)
        await client.get("/v1/agents", headers=h)
        blocked = await client.get("/v1/agents", headers=h)
        assert blocked.status_code == 429
        assert blocked.headers["RateLimit-Remaining"] == "0"
        assert int(blocked.headers["Retry-After"]) > 0

        # Limits are per user: another user is unaffected.
        other = await client.get("/v1/agents", headers=auth_headers("rl-org", sub="someone_else"))
        assert other.status_code == 200
