"""TLS trust for outbound HTTPS (OpenAI via LiteLLM, Clerk Backend API).

httpx defaults to certifi's bundle, which does not contain enterprise / OS-managed
roots (e.g. a TLS-inspecting corporate proxy). ``ssl.create_default_context()``
loads the operating system's trust store instead — Windows cert store locally,
the distro CA bundle on Fly — while keeping full certificate + hostname checks.
"""

from __future__ import annotations

import ssl
from functools import lru_cache


@lru_cache
def system_ssl_context() -> ssl.SSLContext:
    return ssl.create_default_context()
