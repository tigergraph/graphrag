"""Startup and shutdown for the selected history backend."""

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from starlette.concurrency import run_in_threadpool

from .db import HttpTransport, StorageError, token_file
from .fence import ProcessFence
from .maintenance import HistoryMaintenance
from .identity import IdentityRegistry, TigerGraphIdentityAuthority
from .repository import TigerGraphHistoryRepository
from .service import HistoryService


def required(env, name):
    value = env.get(name)
    if not value:
        raise ValueError(f"{name} is required for the TigerGraph history backend")
    return value


def integer_setting(env, name, default, lower, upper):
    try:
        value = int(env.get(name, default))
    except (ValueError, TypeError):
        raise ValueError(f"{name} must be an integer from {lower} to {upper}") from None
    if not lower <= value <= upper:
        raise ValueError(f"{name} must be an integer from {lower} to {upper}")
    return value


class HistoryRuntime:
    def __init__(self, backend):
        self.backend = backend
        self.service = self.fence = self.transport = self.identity = self.maintenance = None
        self.maintenance_interval = 0

    @classmethod
    def start(cls, parse_roles, *, env=None, timing=None, recover=True):
        env = os.environ if env is None else env
        backend = env.get("HISTORY_BACKEND", "legacy")
        if backend not in {"legacy", "tigergraph"}:
            raise ValueError("HISTORY_BACKEND must be legacy or tigergraph")
        runtime = cls(backend)
        if backend == "legacy":
            return runtime
        if any(env.get(name, "1") != "1" for name in ("WEB_CONCURRENCY", "UVICORN_WORKERS")):
            raise ValueError("TigerGraph history requires exactly one backend worker")
        storage_origin = required(env, "HISTORY_TIGERGRAPH_URL").rstrip("/")
        authority_origin = required(env, "HISTORY_KNOWLEDGE_URL").rstrip("/")
        if storage_origin == authority_origin:
            raise ValueError("History storage and knowledge identity require distinct origins")
        token_path = required(env, "HISTORY_BEARER_FILE")
        token_file(token_path)
        key_path = required(env, "HISTORY_DIGEST_KEY_FILE")
        try:
            with Path(key_path).open("rb") as stream:
                key = stream.read(1025).strip()
        except OSError:
            raise StorageError("History digest key is unavailable") from None
        if not 32 <= len(key) <= 1024:
            raise ValueError("History digest key must be between 32 and 1024 bytes")
        retention = integer_setting(env, "HISTORY_TRACE_RETENTION_SECONDS", 2592000, 60, 31536000)
        grace = integer_setting(env, "HISTORY_DELETE_GRACE_SECONDS", 604800, 0, 31536000)
        batch = integer_setting(env, "HISTORY_CLEANUP_BATCH_SIZE", 16, 1, 32)
        runtime.maintenance_interval = integer_setting(env, "HISTORY_MAINTENANCE_INTERVAL_SECONDS", 0, 0, 86400)
        admission = integer_setting(env, "HISTORY_ADMISSION_LIMIT", 4, 1, 32)
        turns = integer_setting(env, "HISTORY_MAX_ACTIVE_TURNS", 4, 1, 32)
        registry = IdentityRegistry(required(env, "HISTORY_IDENTITY_FILE"), authority_origin)
        registry.validate()
        runtime.fence = ProcessFence(required(env, "HISTORY_WRITER_FENCE_FILE"))
        runtime.fence.acquire()
        recovering = False
        try:
            runtime.transport = HttpTransport(storage_origin, lambda: token_file(token_path),
                                              ca_file=env.get("HISTORY_STORAGE_CA_FILE"))
            runtime.identity = TigerGraphIdentityAuthority(
                authority_origin, registry, parse_roles, ca_file=env.get("HISTORY_KNOWLEDGE_CA_FILE"),
            )
            repository = TigerGraphHistoryRepository(runtime.transport, key, timing=timing,
                                                     trace_retention_ms=retention * 1000)
            runtime.service = HistoryService(repository, runtime.identity, admission_limit=admission,
                                             active_turn_limit=turns)
            runtime.maintenance = HistoryMaintenance(runtime.service, runtime.fence, grace_ms=grace * 1000,
                                                     batch_size=batch)
            recovering = True
            if recover:
                repository.start()
        except BaseException:
            runtime.close(startup_clean=not recovering)
            raise
        return runtime

    def close(self, *, startup_clean=False):
        if self.fence is None:
            return
        clean = startup_clean
        try:
            if self.service is not None:
                with self.service.repository.access():
                    self.service.closed = True
                    clean = self.service.repository.coordinator.ready
            if self.identity is not None:
                self.identity.close()
            if self.transport is not None:
                self.transport.close()
        finally:
            self.fence.release(clean=clean)


async def run_maintenance(runtime, stopping):
    log = logging.getLogger(__name__)
    while not stopping.is_set():
        try:
            await asyncio.wait_for(stopping.wait(), timeout=runtime.maintenance_interval)
        except asyncio.TimeoutError:
            for policy in ("expired", "deleted"):
                if stopping.is_set():
                    return
                try:
                    await run_in_threadpool(runtime.maintenance.batch, policy)
                except StorageError:
                    log.error("History maintenance halted. A drained restart is required.")
                    return


@asynccontextmanager
async def history_lifespan(app, parse_roles):
    runtime = await run_in_threadpool(HistoryRuntime.start, parse_roles)
    app.state.history_backend = runtime.backend
    app.state.history_service = runtime.service
    app.state.history_maintenance = runtime.maintenance
    stopping = asyncio.Event()
    task = asyncio.create_task(run_maintenance(runtime, stopping)) if runtime.maintenance_interval else None
    try:
        yield
    finally:
        app.state.history_service = None
        app.state.history_maintenance = None
        stopping.set()
        try:
            if task:
                await task
        finally:
            await run_in_threadpool(runtime.close)
