"""Agent service operations, including the demo-agent provisioning hook.

Every mutation writes an ``audit_log`` row (agent / agent_version CUD).
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from vsa_api.modules.agents.models import Agent, AgentVersion
from vsa_api.platform.audit import write_audit
from vsa_api.platform.errors import NotFoundError

_DEMO_SLUG = "demo"
_DEMO_PROMPT = (
    "You are a friendly, concise healthcare front-desk assistant. Help visitors "
    "with general questions and appointment requests. If you are unsure, say so."
)
DEFAULT_TEMPERATURE = 0.7


def _slugify(name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return base or "agent"


def version_temperature(version: AgentVersion) -> float:
    value = (version.spec or {}).get("temperature", DEFAULT_TEMPERATURE)
    return float(value)


async def resolve_actor_id(db: AsyncSession, clerk_user_id: str | None) -> uuid.UUID | None:
    """Map a Clerk user id to our ``user.id`` (global table) for audit attribution."""
    if not clerk_user_id:
        return None
    actor_id: uuid.UUID | None = await db.scalar(
        text('SELECT id FROM "user" WHERE clerk_user_id = :clerk_user_id'),
        {"clerk_user_id": clerk_user_id},
    )
    return actor_id


async def create_agent(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    name: str,
    system_prompt: str,
    temperature: float = DEFAULT_TEMPERATURE,
    actor_clerk_id: str | None = None,
) -> Agent:
    """Create a published agent with its v1 version (frozen: Save = agent + v1)."""
    actor_id = await resolve_actor_id(db, actor_clerk_id)
    agent = Agent(
        org_id=org_id,
        slug=f"{_slugify(name)}-{uuid.uuid4().hex[:6]}",
        name=name,
        status="published",
    )
    db.add(agent)
    await db.flush()
    version = AgentVersion(
        org_id=org_id,
        agent_id=agent.id,
        version=1,
        system_prompt=system_prompt,
        is_published=True,
        published_at=datetime.now(UTC),
        published_by=actor_id,
        spec={"temperature": temperature},
    )
    db.add(version)
    await db.flush()
    await write_audit(
        db,
        org_id=org_id,
        actor_user_id=actor_id,
        action="agent.create",
        resource_type="agent",
        resource_id=agent.id,
        after={"name": name, "status": "published"},
    )
    await write_audit(
        db,
        org_id=org_id,
        actor_user_id=actor_id,
        action="agent_version.create",
        resource_type="agent_version",
        resource_id=version.id,
        after={"version": 1, "temperature": temperature},
    )
    return agent


async def list_agents(db: AsyncSession) -> list[Agent]:
    result = await db.execute(
        select(Agent).where(Agent.deleted_at.is_(None)).order_by(Agent.created_at.desc())
    )
    return list(result.scalars())


async def get_agent(db: AsyncSession, *, agent_id: uuid.UUID) -> Agent:
    agent = await db.scalar(select(Agent).where(Agent.id == agent_id, Agent.deleted_at.is_(None)))
    if agent is None:
        raise NotFoundError("Agent not found.")
    return agent


async def live_version(db: AsyncSession, *, agent_id: uuid.UUID) -> AgentVersion | None:
    version: AgentVersion | None = await db.scalar(
        select(AgentVersion)
        .where(AgentVersion.agent_id == agent_id, AgentVersion.is_published.is_(True))
        .order_by(AgentVersion.version.desc())
        .limit(1)
    )
    return version


async def update_agent(
    db: AsyncSession,
    *,
    agent: Agent,
    name: str | None,
    status: str | None,
    actor_clerk_id: str | None = None,
) -> Agent:
    before = {"name": agent.name, "status": agent.status}
    if name is not None:
        agent.name = name
    if status is not None:
        agent.status = status
    await db.flush()
    await write_audit(
        db,
        org_id=agent.org_id,
        actor_user_id=await resolve_actor_id(db, actor_clerk_id),
        action="agent.update",
        resource_type="agent",
        resource_id=agent.id,
        before=before,
        after={"name": agent.name, "status": agent.status},
    )
    return agent


async def delete_agent(
    db: AsyncSession, *, agent: Agent, actor_clerk_id: str | None = None
) -> None:
    """Soft delete: the row stays (sessions/turns reference it) but disappears from the API."""
    agent.deleted_at = datetime.now(UTC)
    await db.flush()
    await write_audit(
        db,
        org_id=agent.org_id,
        actor_user_id=await resolve_actor_id(db, actor_clerk_id),
        action="agent.delete",
        resource_type="agent",
        resource_id=agent.id,
        before={"name": agent.name, "deleted": False},
        after={"name": agent.name, "deleted": True},
    )


async def create_version(
    db: AsyncSession,
    *,
    agent: Agent,
    system_prompt: str,
    temperature: float,
    actor_clerk_id: str | None = None,
) -> AgentVersion:
    """Publish ``v{n+1}`` and make it live. Existing versions are never mutated (ADR-045)."""
    actor_id = await resolve_actor_id(db, actor_clerk_id)
    current_max = await db.scalar(
        select(AgentVersion.version)
        .where(AgentVersion.agent_id == agent.id)
        .order_by(AgentVersion.version.desc())
        .limit(1)
    )
    version = AgentVersion(
        org_id=agent.org_id,
        agent_id=agent.id,
        version=(current_max or 0) + 1,
        system_prompt=system_prompt,
        is_published=True,
        published_at=datetime.now(UTC),
        published_by=actor_id,
        spec={"temperature": temperature},
    )
    db.add(version)
    if agent.status != "published":
        agent.status = "published"
    await db.flush()
    await write_audit(
        db,
        org_id=agent.org_id,
        actor_user_id=actor_id,
        action="agent_version.create",
        resource_type="agent_version",
        resource_id=version.id,
        after={"version": version.version, "temperature": temperature},
    )
    return version


async def ensure_demo_agent(session: AsyncSession, *, org_id: uuid.UUID) -> None:
    """Create a published Demo Agent (v1) for a new org, idempotently."""
    await session.execute(
        text("SELECT set_config('app.org_id', :org_id, true)"), {"org_id": str(org_id)}
    )
    existing = await session.scalar(
        select(Agent.id).where(Agent.org_id == org_id, Agent.slug == _DEMO_SLUG)
    )
    if existing is not None:
        return

    agent = Agent(org_id=org_id, slug=_DEMO_SLUG, name="Demo Agent", status="published")
    session.add(agent)
    await session.flush()

    version = AgentVersion(
        org_id=org_id,
        agent_id=agent.id,
        version=1,
        system_prompt=_DEMO_PROMPT,
        is_published=True,
        published_at=datetime.now(UTC),
        spec={"temperature": DEFAULT_TEMPERATURE},
    )
    session.add(version)
    await session.flush()
    await write_audit(
        session,
        org_id=org_id,
        actor_user_id=None,
        action="agent.create",
        resource_type="agent",
        resource_id=agent.id,
        after={"name": "Demo Agent", "status": "published", "demo": True},
    )
