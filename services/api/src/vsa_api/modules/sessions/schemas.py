"""API schemas for sessions and turns (ULID-prefixed ids)."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class SessionCreate(BaseModel):
    agent_id: str


class MessageCreate(BaseModel):
    # Bounded so a single request cannot burn an unbounded number of prompt tokens.
    content: str = Field(min_length=1, max_length=8_000)


class SessionOut(BaseModel):
    id: str
    agent_id: str
    agent_version_id: str
    channel: str
    created_at: datetime | None = None


class TurnOut(BaseModel):
    id: str
    idx: int
    role: str
    content: str
    end_reason: str | None = None
