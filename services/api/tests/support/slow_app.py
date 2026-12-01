"""ASGI app for the real-disconnect test (run in a separate uvicorn process).

Wraps the real ``vsa_api`` app but swaps in (a) a self-signed JWKS so tests can
mint tokens and (b) a slow fake LLM stream, so a client can disconnect mid-stream.
Everything else — routing, auth deps, RLS, Postgres, Redis — is the real thing.
"""

from __future__ import annotations

import asyncio
import os
import types

import litellm
from vsa_api.main import app
from vsa_api.platform.auth import clerk

_PUBLIC_KEY = None


def _load_public_key():
    from cryptography.hazmat.primitives import serialization

    return serialization.load_pem_public_key(os.environ["E2E_PUBLIC_KEY_PEM"].encode())


# Test harness patches (the subprocess has no pytest monkeypatch).
setattr(  # noqa: B010
    clerk,
    "_jwk_client",
    lambda: types.SimpleNamespace(
        get_signing_key_from_jwt=lambda _t: types.SimpleNamespace(key=_load_public_key())
    ),
)

_TOKENS = int(os.environ.get("E2E_SLOW_TOKENS", "40"))
_DELAY = float(os.environ.get("E2E_SLOW_DELAY", "0.25"))


def _chunk(content: str):
    delta = types.SimpleNamespace(content=content)
    return types.SimpleNamespace(choices=[types.SimpleNamespace(delta=delta)])


class _SlowStream:
    async def __aiter__(self):
        for i in range(_TOKENS):
            await asyncio.sleep(_DELAY)
            yield _chunk(f"t{i} ")

    async def aclose(self):
        return None


async def _fake_acompletion(**_kwargs):
    return _SlowStream()


setattr(litellm, "acompletion", _fake_acompletion)  # noqa: B010

__all__ = ["app"]
