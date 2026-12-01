"""ADR-046 against a REAL uvicorn process and a REAL TCP disconnect.

The in-process cancel test fakes ``Request.is_disconnected``; this one actually
closes the client socket mid-stream and asserts the server still persists the
partial assistant turn as ``client_cancel`` with a truthful token count and
releases the per-agent concurrency slot. Needs real Postgres (``VSA_DB_URL``) and
real Redis on the configured cache URL; skipped when Redis is unreachable.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from sqlalchemy import text
from vsa_api.config import get_settings
from vsa_api.modules.agents.models import Agent, AgentVersion
from vsa_api.modules.sessions.models import Session
from vsa_api.platform.db.session import TenantScopedSession
from vsa_api.platform.ids import IdType, from_uuid

_TESTS_DIR = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


async def _redis_or_skip():
    from redis.asyncio import from_url

    client = from_url(get_settings().redis_cache_url, decode_responses=True)
    try:
        await client.ping()
    except Exception:
        await client.aclose()
        pytest.skip("real Redis not reachable")
    return client


@pytest.fixture
async def live_server(rsa_key):
    port = _free_port()
    pem = rsa_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    env = {**os.environ, "E2E_PUBLIC_KEY_PEM": pem.decode()}
    proc = subprocess.Popen(  # noqa: ASYNC220, S603 - fixed argv, test-only server
        [
            sys.executable,
            "-m",
            "uvicorn",
            "support.slow_app:app",
            "--app-dir",
            str(_TESTS_DIR),
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 30
    async with httpx.AsyncClient() as probe:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                pytest.fail("uvicorn exited early")
            try:
                if (await probe.get(f"{base}/healthz")).status_code == 200:
                    break
            except httpx.TransportError:
                await asyncio.sleep(0.3)
        else:
            proc.kill()
            pytest.fail("uvicorn did not become healthy")
    yield base
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


async def _assistant_turn(org_id, sid, max_wait=10.0):
    deadline = time.monotonic() + max_wait
    while time.monotonic() < deadline:
        async with TenantScopedSession(str(org_id)) as db:
            row = (
                await db.execute(
                    text(
                        "SELECT content, tokens_out, end_reason FROM turn "
                        "WHERE session_id = :sid AND role = 'assistant'"
                    ),
                    {"sid": sid},
                )
            ).first()
        if row is not None:
            return row
        await asyncio.sleep(0.2)
    return None


async def test_real_tcp_disconnect_persists_client_cancel(make_org, rsa_key, live_server):
    redis = await _redis_or_skip()
    slug = f"real-{uuid.uuid4().hex[:6]}"
    org_id = await make_org(slug=slug)
    async with TenantScopedSession(str(org_id)) as db:
        agent = Agent(org_id=org_id, slug="demo", name="Ava", status="published")
        db.add(agent)
        await db.flush()
        version = AgentVersion(
            org_id=org_id, agent_id=agent.id, version=1, system_prompt="Hi", is_published=True
        )
        db.add(version)
        await db.flush()
        row = Session(org_id=org_id, agent_id=agent.id, agent_version_id=version.id)
        db.add(row)
        await db.flush()
        sid, agent_id = row.id, agent.id

    now = dt.datetime.now(tz=dt.UTC)
    token = jwt.encode(
        {
            "sub": f"user_{slug}",
            "iat": now,
            "exp": now + dt.timedelta(minutes=5),
            "org_slug": slug,
            "org_role": "org:admin",
        },
        rsa_key,
        algorithm="RS256",
    )
    url = f"{live_server}/v1/sessions/{from_uuid(IdType.SESSION, sid)}/messages/stream"

    seen = 0
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            async with client.stream(
                "POST",
                url,
                json={"content": "hello"},
                headers={"Authorization": f"Bearer {token}"},
            ) as resp:
                assert resp.status_code == 200
                async for line in resp.aiter_lines():
                    if line.startswith("data: ") and json.loads(line[6:])["op"] == "token":
                        seen += 1
                        if seen == 3:
                            break  # leaving the context closes the socket mid-stream

        turn = await _assistant_turn(org_id, sid)
        assert turn is not None, "assistant turn was not persisted after a real disconnect"
        assert turn.end_reason == "client_cancel"
        # Truthful partial count: at least what we saw, far less than the full 40.
        assert 3 <= turn.tokens_out < 20, turn.tokens_out
        assert turn.content.startswith("t0 t1 t2")

        # The per-agent concurrency slot must be released after the cancel.
        for _ in range(20):
            if int(await redis.get(f"concurrency:agent:{agent_id}") or 0) == 0:
                break
            await asyncio.sleep(0.2)
        assert int(await redis.get(f"concurrency:agent:{agent_id}") or 0) == 0
    finally:
        await redis.aclose()
