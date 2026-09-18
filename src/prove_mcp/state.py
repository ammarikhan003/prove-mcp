"""Process-wide application state, built once by the MCP server's lifespan
and read by every tool call.

Deliberately a plain module-level singleton rather than something threaded
through MCP's per-request Context: the SDK's Context/lifespan plumbing has
changed shape across major versions (see README's "SDK version" note), and
tool logic in this codebase doesn't need per-request isolation -- pools,
config, and the schema cache are all safely shared across concurrent calls.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import asyncpg

from . import audit, db
from .config import AppConfig
from .introspection import SchemaCache


@dataclass
class AppState:
    config: AppConfig
    agent_pool: asyncpg.Pool
    audit_pool: asyncpg.Pool
    schema_cache: SchemaCache
    cleanup_task: asyncio.Task | None = None


_state: AppState | None = None


async def initialize(config: AppConfig | None = None) -> AppState:
    global _state
    if _state is not None:
        return _state

    cfg = config or AppConfig.from_env()

    agent_pool = await db.create_agent_pool(
        cfg.agent_dsn,
        statement_timeout_ms=cfg.statement_timeout_ms,
        idle_in_transaction_timeout_ms=cfg.idle_in_transaction_timeout_ms,
        min_size=cfg.agent_pool_min_size,
        max_size=cfg.agent_pool_max_size,
    )
    audit_pool = await audit.create_audit_pool(
        cfg.audit_dsn,
        min_size=cfg.audit_pool_min_size,
        max_size=cfg.audit_pool_max_size,
    )

    if cfg.audit_auto_migrate:
        await audit.ensure_schema(audit_pool)

    schema_cache = SchemaCache(
        pool=agent_pool,
        allowed_schemas=cfg.allowed_schemas,
        ttl_seconds=cfg.schema_cache_ttl_seconds,
    )

    cleanup_task = asyncio.create_task(
        audit.cleanup_loop(
            audit_pool,
            retention_days=cfg.audit_retention_days,
            interval_seconds=cfg.audit_cleanup_interval_seconds,
        )
    )

    _state = AppState(
        config=cfg,
        agent_pool=agent_pool,
        audit_pool=audit_pool,
        schema_cache=schema_cache,
        cleanup_task=cleanup_task,
    )
    return _state


def get() -> AppState:
    if _state is None:
        raise RuntimeError("Application state not initialized -- call state.initialize() first.")
    return _state


async def shutdown() -> None:
    global _state
    if _state is None:
        return
    if _state.cleanup_task is not None:
        _state.cleanup_task.cancel()
        try:
            await _state.cleanup_task
        except asyncio.CancelledError:
            pass
    await _state.agent_pool.close()
    await _state.audit_pool.close()
    _state = None
