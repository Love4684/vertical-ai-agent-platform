"""Sentry initialization with a PII-scrubbing ``before_send`` hook.

The hook runs ``scrub`` over the whole event, so nested breadcrumbs and request
data are sanitized, not just top-level fields.
"""

from __future__ import annotations

import sentry_sdk
from sentry_sdk.types import Event, Hint

from vsa_api.platform.pii import scrub


def _before_send(event: Event, _hint: Hint) -> Event | None:
    # scrub() is structure-preserving (dict in, dict out), so the result is still an Event.
    scrubbed: Event = scrub(event)
    return scrubbed


def init_sentry(dsn: str, environment: str) -> None:
    if not dsn:
        return
    sentry_sdk.init(
        dsn=dsn,
        environment=environment,
        send_default_pii=False,
        before_send=_before_send,
        traces_sample_rate=0.0,
    )
