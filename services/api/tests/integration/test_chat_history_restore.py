"""Contract the console's Test Chat relies on to restore history after a refresh.

The page keeps the active session id in its URL (``/agents/{id}?session=...``).
On reload it calls ``GET /v1/sessions/{id}`` (to confirm the session belongs to
this agent) and ``GET /v1/sessions/{id}/turns`` (to rebuild the transcript,
including stopped/failed markers). These tests pin that contract against real
Postgres with the LLM stubbed.
"""

from __future__ import annotations

import json
import types

import pytest
from httpx import ASGITransport, AsyncClient
from vsa_api.main import app
from vsa_api.modules.runtime import llm
from vsa_api.modules.sessions import service
from vsa_api.platform.db.session import TenantScopedSession
from vsa_api.platform.ids import to_uuid


def _chunk(content):
    delta = types.SimpleNamespace(content=content)
    return types.SimpleNamespace(choices=[types.SimpleNamespace(delta=delta)])


class _Stream:
    def __init__(self, contents):
        self._contents = contents

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for content in self._contents:
            yield _chunk(content)

    async def aclose(self):
        return None


@pytest.fixture
def fake_llm(monkeypatch):
    replies = iter([["Hello", " there"], ["Your name", " is Priya"]])

    async def fake_acompletion(**kwargs):
        return _Stream(next(replies, ["ok"]))

    monkeypatch.setattr(llm.litellm, "acompletion", fake_acompletion)


async def _create_agent(client, headers, name, key):
    resp = await client.post(
        "/v1/agents",
        json={"name": name, "system_prompt": "Be helpful.", "temperature": 0.2},
        headers={**headers, "Idempotency-Key": key},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _create_session(client, headers, agent_id, key):
    resp = await client.post(
        "/v1/sessions", json={"agent_id": agent_id}, headers={**headers, "Idempotency-Key": key}
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _send(client, headers, session_id, content):
    async with client.stream(
        "POST",
        f"/v1/sessions/{session_id}/messages/stream",
        json={"content": content},
        headers=headers,
    ) as resp:
        assert resp.status_code == 200, await resp.aread()
        events = [
            json.loads(line[6:]) async for line in resp.aiter_lines() if line.startswith("data: ")
        ]
    assert events[-1] == {"op": "done", "end_reason": "stop"}


async def test_refresh_restores_full_transcript_in_order(make_org, auth_headers, fake_llm):
    await make_org(slug="restore-org")
    h = auth_headers("restore-org")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        agent_id = await _create_agent(client, h, "Ava", "restore-agent")
        sid = await _create_session(client, h, agent_id, "restore-session")
        await _send(client, h, sid, "Hi, I'm Priya")
        await _send(client, h, sid, "What is my name?")

        # --- simulated refresh: a brand-new page load knows only the URL ---
        session = await client.get(f"/v1/sessions/{sid}", headers=h)
        turns = await client.get(f"/v1/sessions/{sid}/turns", headers=h)

    assert session.status_code == 200
    assert session.json()["agent_id"] == agent_id  # page can verify ownership
    assert turns.status_code == 200
    body = turns.json()
    assert [t["idx"] for t in body] == sorted(t["idx"] for t in body)
    assert [(t["role"], t["content"]) for t in body] == [
        ("user", "Hi, I'm Priya"),
        ("assistant", "Hello there"),
        ("user", "What is my name?"),
        ("assistant", "Your name is Priya"),
    ]
    assert all(t["end_reason"] is None for t in body)  # normal completions


async def test_restored_transcript_keeps_stopped_and_failed_markers(make_org, auth_headers):
    org = await make_org(slug="restore-markers")
    h = auth_headers("restore-markers")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        agent_id = await _create_agent(client, h, "Ava", "markers-agent")
        sid = await _create_session(client, h, agent_id, "markers-session")

    async with TenantScopedSession(str(org)) as db:
        for idx, role, content, end_reason in (
            (0, "user", "long question", None),
            (1, "assistant", "", "client_cancel"),
            (2, "user", "again", None),
            (3, "assistant", "partial", "error"),
        ):
            await service.append_turn(
                db,
                org_id=org,
                session_id=to_uuid(sid),
                idx=idx,
                role=role,
                content=content,
                end_reason=end_reason,
            )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        turns = (await client.get(f"/v1/sessions/{sid}/turns", headers=h)).json()

    assert [(t["role"], t["content"], t["end_reason"]) for t in turns] == [
        ("user", "long question", None),
        ("assistant", "", "client_cancel"),
        ("user", "again", None),
        ("assistant", "partial", "error"),
    ]


async def test_another_tenant_cannot_restore_the_session(make_org, auth_headers, fake_llm):
    await make_org(slug="restore-owner")
    await make_org(slug="restore-intruder")
    owner = auth_headers("restore-owner")
    intruder = auth_headers("restore-intruder")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        agent_id = await _create_agent(client, owner, "Ava", "owner-agent")
        sid = await _create_session(client, owner, agent_id, "owner-session")
        await _send(client, owner, sid, "private message")

        assert (await client.get(f"/v1/sessions/{sid}", headers=intruder)).status_code == 404
        assert (await client.get(f"/v1/sessions/{sid}/turns", headers=intruder)).status_code == 404


async def test_malformed_or_unknown_session_id_is_404_not_500(make_org, auth_headers):
    # A stale or hand-edited ?session= value must degrade to "start a new chat".
    await make_org(slug="restore-bad-id")
    h = auth_headers("restore-bad-id")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for bad in ("not-an-id", "ses_00000000000000000000000000"):
            assert (await client.get(f"/v1/sessions/{bad}", headers=h)).status_code == 404
            assert (await client.get(f"/v1/sessions/{bad}/turns", headers=h)).status_code == 404
