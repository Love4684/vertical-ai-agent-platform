"""Agents API beyond create/list: read, patch, soft-delete, versions, audit, sessions."""

from __future__ import annotations

from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from vsa_api.main import app
from vsa_api.platform.db.session import TenantScopedSession


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _idem(headers: dict[str, str], key: str) -> dict[str, str]:
    return {**headers, "Idempotency-Key": key}


async def _audit_actions(org_id) -> list[str]:
    async with TenantScopedSession(str(org_id)) as db:
        rows = await db.execute(text("SELECT action FROM audit_log ORDER BY created_at, action"))
        return [r[0] for r in rows]


async def test_agent_lifecycle_and_audit(make_org, auth_headers):
    org_id = await make_org(slug="life-org")
    h = auth_headers("life-org")
    async with _client() as client:
        created = await client.post(
            "/v1/agents",
            json={"name": "Front Desk", "system_prompt": "Be kind.", "temperature": 0.2},
            headers=_idem(h, "c1"),
        )
        assert created.status_code == 201, created.text
        agent_id = created.json()["id"]

        detail = await client.get(f"/v1/agents/{agent_id}", headers=h)
        assert detail.status_code == 200
        live = detail.json()["live_version"]
        assert (live["version"], live["temperature"], live["system_prompt"]) == (1, 0.2, "Be kind.")

        patched = await client.patch(
            f"/v1/agents/{agent_id}", json={"name": "Reception"}, headers=_idem(h, "p1")
        )
        assert patched.status_code == 200 and patched.json()["name"] == "Reception"

        v2 = await client.post(
            f"/v1/agents/{agent_id}/versions",
            json={"system_prompt": "Be brief.", "temperature": 0.9},
            headers=_idem(h, "v1"),
        )
        assert v2.status_code == 201 and v2.json()["version"] == 2

        # New sessions pin the newly published (live) version.
        session = await client.post(
            "/v1/sessions", json={"agent_id": agent_id}, headers=_idem(h, "s1")
        )
        assert session.status_code == 201
        assert session.json()["agent_version_id"] == v2.json()["id"]

        listed = await client.get(f"/v1/agents/{agent_id}/sessions", headers=h)
        assert [s["id"] for s in listed.json()] == [session.json()["id"]]

        deleted = await client.delete(f"/v1/agents/{agent_id}", headers=_idem(h, "d1"))
        assert deleted.status_code == 204
        assert (await client.get(f"/v1/agents/{agent_id}", headers=h)).status_code == 404
        assert agent_id not in [a["id"] for a in (await client.get("/v1/agents", headers=h)).json()]
        # A deleted agent can no longer start sessions.
        blocked = await client.post(
            "/v1/sessions", json={"agent_id": agent_id}, headers=_idem(h, "s2")
        )
        assert blocked.status_code == 409

    actions = await _audit_actions(org_id)
    for expected in ("agent.create", "agent.update", "agent.delete", "agent_version.create"):
        assert expected in actions, actions
    assert actions.count("agent_version.create") == 2  # v1 on create + v2


async def test_agent_endpoints_are_tenant_isolated(make_org, auth_headers):
    await make_org(slug="iso-a")
    await make_org(slug="iso-b")
    ha, hb = auth_headers("iso-a"), auth_headers("iso-b")
    async with _client() as client:
        agent_id = (
            await client.post(
                "/v1/agents",
                json={"name": "A", "system_prompt": "p"},
                headers=_idem(ha, "a1"),
            )
        ).json()["id"]

        assert (await client.get(f"/v1/agents/{agent_id}", headers=hb)).status_code == 404
        assert (await client.get(f"/v1/agents/{agent_id}/sessions", headers=hb)).status_code == 404
        patch = await client.patch(
            f"/v1/agents/{agent_id}", json={"name": "pwn"}, headers=_idem(hb, "x1")
        )
        assert patch.status_code == 404
        version = await client.post(
            f"/v1/agents/{agent_id}/versions",
            json={"system_prompt": "pwn"},
            headers=_idem(hb, "x2"),
        )
        assert version.status_code == 404
        delete = await client.delete(f"/v1/agents/{agent_id}", headers=_idem(hb, "x3"))
        assert delete.status_code == 404

        # A still sees an untouched agent.
        assert (await client.get(f"/v1/agents/{agent_id}", headers=ha)).json()["name"] == "A"


async def test_mutations_require_idempotency_key(make_org, auth_headers):
    await make_org(slug="idem-req")
    h = auth_headers("idem-req")
    async with _client() as client:
        agent_id = (
            await client.post(
                "/v1/agents", json={"name": "A", "system_prompt": "p"}, headers=_idem(h, "k")
            )
        ).json()["id"]
        patch = await client.patch(f"/v1/agents/{agent_id}", json={"name": "B"}, headers=h)
        assert patch.status_code == 400
        assert (await client.delete(f"/v1/agents/{agent_id}", headers=h)).status_code == 400
        version = await client.post(
            f"/v1/agents/{agent_id}/versions", json={"system_prompt": "x"}, headers=h
        )
        assert version.status_code == 400


async def test_same_key_on_different_endpoints_does_not_replay(make_org, auth_headers):
    await make_org(slug="scope-org")
    h = _idem(auth_headers("scope-org"), "shared-key")
    async with _client() as client:
        agent = await client.post("/v1/agents", json={"name": "A", "system_prompt": "p"}, headers=h)
        assert agent.status_code == 201
        # Same org + same key, different operation: must run, not replay the agent body.
        session = await client.post(
            "/v1/sessions", json={"agent_id": agent.json()["id"]}, headers=h
        )
        assert session.status_code == 201
        assert session.json()["id"].startswith("ses_")


async def test_failed_mutation_releases_idempotency_key(make_org, auth_headers):
    await make_org(slug="retry-org")
    h = _idem(auth_headers("retry-org"), "retry-key")
    async with _client() as client:
        # Unknown agent -> 404, and the key must NOT stay locked as "in progress".
        missing = "agn_01ARZ3NDEKTSV4RRFFQ69G5FAV"
        first = await client.patch(f"/v1/agents/{missing}", json={"name": "B"}, headers=h)
        assert first.status_code == 404
        second = await client.patch(f"/v1/agents/{missing}", json={"name": "B"}, headers=h)
        assert second.status_code == 404  # not 409
