"""Agent HTTP routes: list/create/read/update/soft-delete and version publishing.

Authenticated, org-scoped (``TenantScopedSession`` + RLS). Mutations require an
``Idempotency-Key`` header (stored in Redis for 24h) and write an audit row.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Response

from vsa_api.modules.agents import service
from vsa_api.modules.agents.models import Agent, AgentVersion
from vsa_api.modules.agents.schemas import (
    AgentCreate,
    AgentDetailOut,
    AgentOut,
    AgentUpdate,
    VersionCreate,
    VersionOut,
)
from vsa_api.platform.auth.deps import Principal, require_org_id, require_principal
from vsa_api.platform.cache.redis import get_cache_redis
from vsa_api.platform.db.session import TenantScopedSession
from vsa_api.platform.errors import DomainError
from vsa_api.platform.idempotency import run_idempotent
from vsa_api.platform.ids import IdType, from_uuid, to_uuid
from vsa_api.platform.ratelimit import enforce_rate_limit

router = APIRouter(prefix="/v1/agents", tags=["agents"], dependencies=[Depends(enforce_rate_limit)])


def _to_out(agent: Agent) -> AgentOut:
    return AgentOut(
        id=from_uuid(IdType.AGENT, agent.id),
        slug=agent.slug,
        name=agent.name,
        status=agent.status,
    )


def _version_out(version: AgentVersion) -> VersionOut:
    return VersionOut(
        id=from_uuid(IdType.AGENT_VERSION, version.id),
        version=version.version,
        system_prompt=version.system_prompt,
        temperature=service.version_temperature(version),
        is_published=version.is_published,
    )


def _require_key(idempotency_key: str | None) -> str:
    if not idempotency_key:
        raise DomainError("Idempotency-Key header is required.")
    return idempotency_key


@router.get("", response_model=list[AgentOut])
async def list_agents(
    org_id: Annotated[uuid.UUID, Depends(require_org_id)],
) -> list[AgentOut]:
    async with TenantScopedSession(str(org_id)) as db:
        return [_to_out(agent) for agent in await service.list_agents(db)]


@router.post("", response_model=AgentOut, status_code=201)
async def create_agent(
    body: AgentCreate,
    org_id: Annotated[uuid.UUID, Depends(require_org_id)],
    principal: Annotated[Principal, Depends(require_principal)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> AgentOut:
    key = _require_key(idempotency_key)

    async def produce() -> dict[str, Any]:
        async with TenantScopedSession(str(org_id)) as db:
            agent = await service.create_agent(
                db,
                org_id=org_id,
                name=body.name,
                system_prompt=body.system_prompt,
                temperature=body.temperature,
                actor_clerk_id=principal.user_id,
            )
            return _to_out(agent).model_dump()

    result, _replayed = await run_idempotent(
        get_cache_redis(),
        org_id=str(org_id),
        idempotency_key=key,
        produce=produce,
        scope="agents.create",
    )
    return AgentOut(**result)


@router.get("/{agent_id}", response_model=AgentDetailOut)
async def get_agent(
    agent_id: str,
    org_id: Annotated[uuid.UUID, Depends(require_org_id)],
) -> AgentDetailOut:
    async with TenantScopedSession(str(org_id)) as db:
        agent = await service.get_agent(db, agent_id=to_uuid(agent_id))
        version = await service.live_version(db, agent_id=agent.id)
        return AgentDetailOut(
            **_to_out(agent).model_dump(),
            live_version=_version_out(version) if version else None,
        )


@router.patch("/{agent_id}", response_model=AgentOut)
async def update_agent(
    agent_id: str,
    body: AgentUpdate,
    org_id: Annotated[uuid.UUID, Depends(require_org_id)],
    principal: Annotated[Principal, Depends(require_principal)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> AgentOut:
    key = _require_key(idempotency_key)
    target = to_uuid(agent_id)

    async def produce() -> dict[str, Any]:
        async with TenantScopedSession(str(org_id)) as db:
            agent = await service.get_agent(db, agent_id=target)
            await service.update_agent(
                db,
                agent=agent,
                name=body.name,
                status=body.status,
                actor_clerk_id=principal.user_id,
            )
            return _to_out(agent).model_dump()

    result, _ = await run_idempotent(
        get_cache_redis(),
        org_id=str(org_id),
        idempotency_key=key,
        produce=produce,
        scope=f"agents.update:{agent_id}",
    )
    return AgentOut(**result)


@router.delete("/{agent_id}", status_code=204)
async def delete_agent(
    agent_id: str,
    org_id: Annotated[uuid.UUID, Depends(require_org_id)],
    principal: Annotated[Principal, Depends(require_principal)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> Response:
    key = _require_key(idempotency_key)
    target = to_uuid(agent_id)

    async def produce() -> dict[str, Any]:
        async with TenantScopedSession(str(org_id)) as db:
            agent = await service.get_agent(db, agent_id=target)
            await service.delete_agent(db, agent=agent, actor_clerk_id=principal.user_id)
            return {"deleted": True}

    await run_idempotent(
        get_cache_redis(),
        org_id=str(org_id),
        idempotency_key=key,
        produce=produce,
        scope=f"agents.delete:{agent_id}",
    )
    return Response(status_code=204)


@router.post("/{agent_id}/versions", response_model=VersionOut, status_code=201)
async def create_version(
    agent_id: str,
    body: VersionCreate,
    org_id: Annotated[uuid.UUID, Depends(require_org_id)],
    principal: Annotated[Principal, Depends(require_principal)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> VersionOut:
    key = _require_key(idempotency_key)
    target = to_uuid(agent_id)

    async def produce() -> dict[str, Any]:
        async with TenantScopedSession(str(org_id)) as db:
            agent = await service.get_agent(db, agent_id=target)
            version = await service.create_version(
                db,
                agent=agent,
                system_prompt=body.system_prompt,
                temperature=body.temperature,
                actor_clerk_id=principal.user_id,
            )
            return _version_out(version).model_dump()

    result, _ = await run_idempotent(
        get_cache_redis(),
        org_id=str(org_id),
        idempotency_key=key,
        produce=produce,
        scope=f"agents.version:{agent_id}",
    )
    return VersionOut(**result)
