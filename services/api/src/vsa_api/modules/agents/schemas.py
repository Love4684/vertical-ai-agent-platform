"""API schemas for agents (ULID-prefixed ids)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class AgentCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    system_prompt: str = Field(min_length=1, max_length=20_000)
    temperature: float = Field(default=0.7, ge=0.0, le=2.0)


class AgentUpdate(BaseModel):
    """Metadata edit. Prompt/temperature changes ship as a new version."""

    name: str | None = Field(default=None, min_length=1, max_length=120)
    status: Literal["draft", "published"] | None = None


class VersionCreate(BaseModel):
    system_prompt: str = Field(min_length=1, max_length=20_000)
    temperature: float = Field(default=0.7, ge=0.0, le=2.0)


class AgentOut(BaseModel):
    id: str
    slug: str
    name: str
    status: str


class VersionOut(BaseModel):
    id: str
    version: int
    system_prompt: str
    temperature: float
    is_published: bool


class AgentDetailOut(AgentOut):
    """Agent plus its live (latest published) version, when one exists."""

    live_version: VersionOut | None = None
