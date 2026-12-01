"""Test-session bootstrap: keep the suite hermetic against a developer's real ``.env``.

``Settings`` reads ``services/api/.env`` (real Clerk issuer / webhook secret). The
tests mint their own self-signed tokens and webhook signatures, so pin those two
values here — process env wins over the env file — before ``vsa_api`` is imported.
"""

from __future__ import annotations

import base64
import os

os.environ["CLERK_ISSUER"] = ""
os.environ["CLERK_WEBHOOK_SIGNING_SECRET"] = (
    "whsec_" + base64.b64encode(b"webhook-test-secret").decode()
)
