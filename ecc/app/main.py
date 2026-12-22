# Copyright (c) 2024-2026 TigerGraph, Inc.
#
# This program may be redistributed and/or modified under the terms of the GNU
# Affero General Public License as published by the Free Software Foundation,
# either version 3 of the License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful, but WITHOUT
# ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS
# FOR A PARTICULAR PURPOSE. See the GNU Affero General Public License for more
# details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

import hashlib
import inspect
import os

os.environ["ECC"] = "true"
import json
import time
import logging
from contextlib import asynccontextmanager
from threading import Lock, Thread
from typing import Callable

import asyncio
import requests
import graphrag
import supportai
from eventual_consistency_checker import EventualConsistencyChecker
from fastapi import BackgroundTasks, Depends, FastAPI, Request, Response, status, HTTPException
from fastapi.security.http import HTTPBasicCredentials, HTTPAuthorizationCredentials
from base64 import b64decode

from common.utils import run_usage
from common.config import (
    db_config,
    graphrag_config,
    get_embedding_service,
    get_llm_service,
    get_completion_config,
    get_graphrag_config,
    reload_db_config,
    validate_graphname,
)
from common.db.connections import elevate_db_connection_to_token, get_db_connection_id_token
from common.embeddings.base_embedding_store import EmbeddingStore
from common.embeddings.tigergraph_embedding_store import TigerGraphEmbeddingStore
from common.logs.logwriter import LogWriter
from common.metrics.tg_proxy import TigerGraphConnectionProxy
from common.py_schemas.schemas import SupportAIMethod

logger = logging.getLogger(__name__)
consistency_checkers = {}
running_tasks = {}  # Track running graphrag rebuild tasks


@asynccontextmanager
async def lifespan(_: FastAPI):
    if not graphrag_config.get("enable_consistency_checker", False):
        LogWriter.info("Eventual Consistency Checker not run on startup")

    else:
        startup_checkers = graphrag_config.get("graph_names", [])
        for graphname in startup_checkers:
            conn = elevate_db_connection_to_token(
                db_config.get("hostname"),
                db_config.get("username"),
                db_config.get("password"),
                graphname,
                async_conn=True
            )
            start_ecc_in_thread(graphname, conn)
    yield
    LogWriter.info("ECC Shutdown")


app = FastAPI(lifespan=lifespan)


def start_ecc_in_thread(graphname: str, conn: TigerGraphConnectionProxy):
    thread = Thread(
        target=initialize_eventual_consistency_checker,
        args=(graphname, conn),
        daemon=True,
    )
    thread.start()
    LogWriter.info(f"Eventual consistency checker started for graph {graphname}")


def initialize_eventual_consistency_checker(
    graphname: str, conn: TigerGraphConnectionProxy
):
    if graphname in consistency_checkers:
        return consistency_checkers[graphname]

    try:
        maj, minor, patch = conn.getVer().split(".")
        if maj >= "4" and minor >= "2":
            # TigerGraph native vector support
            embedding_store = TigerGraphEmbeddingStore(
                conn,
                get_embedding_service(),
                support_ai_instance=False,
            )
        else:
            raise ValueError(
                f"TigerGraph version {maj}.{minor}.{patch} is not supported. "
                "Requires >= 4.2."
            )
        graph_cfg = get_graphrag_config(graphname)
        index_names = graph_cfg.get(
            "indexes",
            ["DocumentChunk", "Community"],
        )

        if graph_cfg.get("extractor") == "llm":
            from common.extractors import LLMEntityRelationshipExtractor

            extractor = LLMEntityRelationshipExtractor(
                get_llm_service(get_completion_config(graphname))
            )
        else:
            raise ValueError("Invalid extractor type")

        checker = EventualConsistencyChecker(
            graph_cfg.get("process_interval_seconds", 300),
            graph_cfg.get("cleanup_interval_seconds", 300),
            graphname,
            get_embedding_service(),
            embedding_store,
            index_names,
            conn,
            extractor,
            graph_cfg.get("checker_batch_size", graph_cfg.get("batch_size", 100)),
        )
        consistency_checkers[graphname] = checker

        # start the main ECC process that searches for new vertices that need to be processed
        checker.initialize()

        return checker
    except Exception as e:
        LogWriter.error(
            f"Failed to start eventual consistency checker for graph {graphname}: {e}"
        )


def start_func_in_thread(f: Callable, *args, **kwargs):
    thread = Thread(
        target=f,
        args=args,
        kwargs=kwargs,
        daemon=True,
    )
    thread.start()
    LogWriter.info(f'Thread started for function: "{f.__name__}"')

def auth_credentials(
    request: Request,
):
    auth = request.headers.get("Authorization")
    if not auth:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing Authorization header")

    scheme, _, credentials = auth.strip().partition(" ")
    credentials = credentials.strip()
    if scheme == "Bearer" and credentials:
        credentials = HTTPAuthorizationCredentials(scheme=scheme, credentials=credentials)
        return credentials

    elif scheme == "Basic":
        try:
            username, sep, password = b64decode(credentials, validate=True).decode().partition(":")
        except ValueError:
            sep = ""
        if not sep:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Malformed Basic credentials")
        credentials = HTTPBasicCredentials(username=username, password=password)
        return credentials
    else:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unsupported auth scheme")


# Callers that TigerGraph let read a graph's schema, by hash of the graph and
# the Authorization header, until the time stored. The UI asks for the
# rebuild status every few seconds.
_STATUS_CALLER_SECONDS = 60
_status_callers: dict = {}
_status_callers_lock = Lock()


def _check_status_caller(request: Request, graphname: str, credentials) -> None:
    """Raise unless TigerGraph lets the caller read the schema of graphname:
    401 or 403 for a refused sign-in or graph, 503 when TigerGraph cannot be
    asked."""
    try:
        validate_graphname(graphname)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown graph")
    key = hashlib.sha256("\n".join((
        str(db_config.get("hostname")), graphname, request.headers.get("Authorization", "")
    )).encode()).digest()
    now = time.monotonic()
    with _status_callers_lock:
        if _status_callers.get(key, 0) > now:
            return
    try:
        if isinstance(credentials, HTTPBasicCredentials):
            conn = elevate_db_connection_to_token(
                db_config.get("hostname"), credentials.username, credentials.password, graphname)
        else:
            conn = get_db_connection_id_token(graphname, credentials.credentials)
        conn.getVertexTypes(force=True)
    except HTTPException:
        raise
    except Exception as e:
        if isinstance(e, (requests.ConnectionError, requests.Timeout)):
            LogWriter.warning(f"Could not ask TigerGraph who requests the rebuild status: {e}")
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                                detail="TigerGraph is not available to verify the user")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail=f"The user cannot read graph {graphname}")
    with _status_callers_lock:
        for k in [k for k, t in _status_callers.items() if t <= now]:
            del _status_callers[k]
        _status_callers[key] = now + _STATUS_CALLER_SECONDS


@app.get("/")
def root():
    LogWriter.info(f"Healthcheck")
    return {"status": "ok"}


@app.get("/version")
def version():
    """Return image-build version info. ``VERSION`` is the repo-root
    file copied into the image; ``BUILD_DATE`` is stamped at build
    time by the Dockerfile. Both fall back to ``unknown`` when the
    files aren't present.
    """
    def _safe_read(path: str) -> str:
        try:
            with open(path) as f:
                return f.read().strip()
        except Exception:
            return "unknown"

    return {
        "component": "graphrag-ecc",
        "version": _safe_read("/code/VERSION"),
        "build_date": _safe_read("/code/BUILD_DATE"),
    }


@app.get("/{graphname}/{ecc_method}/rebuild_status")
def rebuild_status(
    graphname: str,
    ecc_method: str,
    request: Request,
    response: Response,
    credentials = Depends(auth_credentials),
):
    """
    Check if a rebuild is currently running for the specified graph and method.
    Returns the status without triggering a new rebuild. The caller must be
    able to read the graph's schema in TigerGraph.
    """
    _check_status_caller(request, graphname, credentials)
    task_key = f"{graphname}:{ecc_method}"
    
    if ecc_method not in [SupportAIMethod.SUPPORTAI, SupportAIMethod.GRAPHRAG]:
        response.status_code = status.HTTP_404_NOT_FOUND
        return {
            "error": f"Method unsupported, must be {SupportAIMethod.SUPPORTAI} or {SupportAIMethod.GRAPHRAG}"
        }
    
    if task_key in running_tasks:
        task_info = running_tasks[task_key]
        return {
            "graphname": graphname,
            "method": ecc_method,
            "is_running": task_info.get("status") == "running",
            "status": task_info.get("status"),
            "stage": task_info.get("stage"),
            "progress_current": task_info.get("progress_current"),
            "progress_total": task_info.get("progress_total"),
            "progress_pct": task_info.get("progress_pct"),
            "started_at": task_info.get("started_at"),
            "completed_at": task_info.get("completed_at"),
            "failed_at": task_info.get("failed_at"),
            "error": task_info.get("error"),
            "warnings": task_info.get("warnings"),
            "communities_incomplete": task_info.get("communities_incomplete"),
            "removed_versions": task_info.get("removed_versions"),
            "usage": task_info.get("usage"),
        }
    
    return {
        "graphname": graphname,
        "method": ecc_method,
        "is_running": False,
        "status": "idle"
    }


def _set_stage(
    task_key: str,
    msg: str,
    current=None,
    total=None,
    clear_progress: bool = False,
) -> None:
    """Update the human-readable stage label for an in-flight task.

    Optional *current*/*total* populate a progress bar. Progress fields
    are left unchanged unless new values are provided or
    *clear_progress* is True — otherwise a later stage string (e.g.
    from stream_docs finishing early) would wipe the chunking bar
    before the UI can poll it.
    """
    info = running_tasks.get(task_key)
    if info is None:
        return
    info["stage"] = msg
    if current is not None and total is not None and total > 0:
        info["progress_current"] = int(current)
        info["progress_total"] = int(total)
        info["progress_pct"] = min(100, int(100 * current / total))
    elif clear_progress:
        info.pop("progress_current", None)
        info.pop("progress_total", None)
        info.pop("progress_pct", None)


async def run_with_tracking(task_key: str, run_func, graphname: str, conn, run_kwargs=None):
    """Wrapper to track running tasks. ``run_kwargs`` go to ``run_func``
    when it takes them."""
    try:
        running_tasks[task_key] = {
            "status": "running",
            "started_at": time.time(),
            "stage": "Preparing rebuild",
        }
        LogWriter.info(f"Starting ECC task: {task_key}")

        # Verify the graph still exists before doing any work
        try:
            await conn.getVertexTypes()
        except Exception as e:
            # Log the real cause (GML-2182). This message once hid an unrelated
            # failure — "Event loop is closed" from a connection reused across
            # event loops — and sent debugging the wrong way. The cause stays out
            # of the message itself, which is shown to operators.
            LogWriter.error(
                f"Graph check failed for '{graphname}': {type(e).__name__}: {e}"
            )
            raise Exception(
                f"Graph '{graphname}' does not exist or is not accessible"
            ) from e

        # Reload config at the start of each job to ensure latest settings are used
        LogWriter.info("Reloading configuration for new job...")
        from common.config import reload_llm_config, reload_graphrag_config, reload_db_config

        llm_result = reload_llm_config()
        if llm_result["status"] == "success":
            LogWriter.info(f"LLM config reloaded: {llm_result['message']}")
            completion_service = get_completion_config(graphname)
            ecc_model = completion_service.get("llm_model", "unknown")
            ecc_provider = completion_service.get("llm_service", "unknown")
            LogWriter.info(
                f"[ECC] Using completion model={ecc_model} (provider={ecc_provider})"
            )
        else:
            LogWriter.warning(f"LLM config reload had issues: {llm_result['message']}")

        db_result = reload_db_config()
        if db_result["status"] == "success":
            LogWriter.info(
                f"DB config reloaded: {db_result['message']} "
                f"(host={db_config.get('hostname')}, "
                f"restppPort={db_config.get('restppPort')}, "
                f"gsPort={db_config.get('gsPort')})"
            )
        else:
            LogWriter.warning(f"DB config reload had issues: {db_result['message']}")

        graphrag_result = reload_graphrag_config()
        if graphrag_result["status"] == "success":
            LogWriter.info(f"GraphRAG config reloaded: {graphrag_result['message']}")
        else:
            LogWriter.warning(f"GraphRAG config reload had issues: {graphrag_result['message']}")
        
        # Now run the actual job with fresh config. Pass a progress
        # callback so sub-phases can surface in the UI rebuild dialog, and
        # the options, to a ``run_func`` that takes them (the supportai
        # legacy path takes neither).
        def progress_cb(msg, current=None, total=None, clear_progress=False):
            _set_stage(
                task_key,
                msg,
                current=current,
                total=total,
                clear_progress=clear_progress,
            )

        params = inspect.signature(run_func).parameters
        kwargs = {**(run_kwargs or {}), "progress": progress_cb}
        kwargs = {k: v for k, v in kwargs.items() if k in params}
        with run_usage.track_run(run_usage.REBUILD, graphname) as usage:
            result = await run_func(graphname, conn, **kwargs)
        completion = {"status": "completed", "completed_at": time.time(),
                      "usage": usage.summary()}
        # Carry any partial-success info (e.g. community summaries left
        # incomplete) into the completion status so the UI can warn instead of
        # reporting a flat success.
        if isinstance(result, dict):
            warnings = result.get("warnings") or []
            if warnings:
                completion["warnings"] = warnings
            if result.get("communities_incomplete"):
                completion["communities_incomplete"] = result["communities_incomplete"]
            if result.get("removed_versions"):
                completion["removed_versions"] = result["removed_versions"]
        running_tasks[task_key] = completion
        LogWriter.info(f"Completed ECC task: {task_key}")
    except Exception as e:
        running_tasks[task_key] = {"status": "failed", "error": str(e), "failed_at": time.time()}
        LogWriter.error(f"Failed ECC task {task_key}: {str(e)}")
        raise
    finally:
        # Clean up completed/failed tasks after 5 minutes
        asyncio.create_task(cleanup_task_status(task_key, delay=300))


async def cleanup_task_status(task_key: str, delay: int):
    """Remove task status after delay"""
    await asyncio.sleep(delay)
    if task_key in running_tasks and running_tasks[task_key]["status"] != "running":
        del running_tasks[task_key]
        LogWriter.info(f"Cleaned up task status for: {task_key}")


@app.get("/{graphname}/{ecc_method}/consistency_update")
@app.get("/{graphname}/{ecc_method}/consistency_status")
def consistency_update(
    graphname: str,
    ecc_method: str,
    background: BackgroundTasks,
    response: Response,
    credentials = Depends(auth_credentials),
    remove_replaced: bool = False,
):
    """Start a rebuild. With ``remove_replaced``, the rebuild also removes
    the chunks and images of replaced document versions, and the entities
    only they mention."""
    db_result = reload_db_config()
    if db_result["status"] == "success":
        LogWriter.info(
            f"DB config reloaded: {db_result['message']} "
            f"(host={db_config.get('hostname')}, "
            f"restppPort={db_config.get('restppPort')}, "
            f"gsPort={db_config.get('gsPort')})"
        )
    else:
        LogWriter.warning(f"DB config reload had issues: {db_result['message']}")

    if isinstance(credentials, HTTPBasicCredentials):
        conn = elevate_db_connection_to_token(
            db_config.get("hostname"),
            credentials.username,
            credentials.password,
            graphname,
            async_conn=True
        )
    elif isinstance(credentials, HTTPAuthorizationCredentials):
        conn = get_db_connection_id_token(
            graphname,
            credentials.credentials,
            async_conn=True
        )
    else:
        raise HTTPException(status_code=401, detail="Invalid authentication credentials")

    asyncio.run(conn.customizeHeader(
        timeout=db_config.get("default_timeout", 300) * 1000, responseSize=5000000
    ))

    logger.info(f"Connection timeout set is {conn.responseConfigHeader}")
    
    # Check if already running
    task_key = f"{graphname}:{ecc_method}"
    if task_key in running_tasks and running_tasks[task_key].get("status") == "running":
        LogWriter.warning(f"ECC task already running for {task_key}")
        return {
            "status": "already_running",
            "message": f"A rebuild is already in progress for {graphname}",
            "started_at": running_tasks[task_key].get("started_at")
        }
    
    match ecc_method:
        case SupportAIMethod.SUPPORTAI:
            background.add_task(run_with_tracking, task_key, supportai.run, graphname, conn)
            ecc_status = f"SupportAI initialization on {graphname} {time.ctime()}"       
        case SupportAIMethod.GRAPHRAG:
            background.add_task(run_with_tracking, task_key, graphrag.run, graphname, conn,
                                {"remove_replaced": remove_replaced})
            ecc_status = f"GraphRAG initialization on {conn.graphname} {time.ctime()}"
        case _:
            response.status_code = status.HTTP_404_NOT_FOUND
            return f"Method unsupported, must be {SupportAIMethod.SUPPORTAI}, {SupportAIMethod.GRAPHRAG}"

    return {"status": "submitted", "message": ecc_status}


def _regen_build_conn(graphname, credentials):
    """Async DB connection for a regenerate action (mirrors consistency_update
    auth handling)."""
    reload_db_config()
    if isinstance(credentials, HTTPBasicCredentials):
        conn = elevate_db_connection_to_token(
            db_config.get("hostname"), credentials.username, credentials.password,
            graphname, async_conn=True,
        )
    elif isinstance(credentials, HTTPAuthorizationCredentials):
        conn = get_db_connection_id_token(
            graphname, credentials.credentials, async_conn=True
        )
    else:
        raise HTTPException(status_code=401, detail="Invalid authentication credentials")
    asyncio.run(conn.customizeHeader(
        timeout=db_config.get("default_timeout", 300) * 1000, responseSize=5000000
    ))
    return conn


async def _run_regen(graphname, credentials, task_suffix, run_func):
    """Run a targeted regenerate action and return its counts. Refuses while
    a rebuild or the same action is already in flight (they both write
    embeddings).

    The action runs on the service's event loop, as the rebuild does. The
    LLM and embedding clients are shared, and a client must not be used from
    more than one event loop: a new loop per request (asyncio.run) let a
    connection opened in one request be used or closed in the next."""
    rebuild_key = f"{graphname}:graphrag"
    if rebuild_key in running_tasks and running_tasks[rebuild_key].get("status") == "running":
        raise HTTPException(
            status_code=409,
            detail=f"A rebuild is in progress for {graphname}; retry after it completes.",
        )
    task_key = f"{graphname}:{task_suffix}"
    if task_key in running_tasks and running_tasks[task_key].get("status") == "running":
        raise HTTPException(status_code=409, detail=f"{task_suffix} already running for {graphname}")
    # Marked running before the first await: a second request that arrives
    # while the connection is being built must see it and get the 409.
    running_tasks[task_key] = {"status": "running", "started_at": time.time()}
    try:
        # Building the connection runs its own short-lived loop
        # (asyncio.run), so it runs in a worker thread; the connection opens
        # its session on this loop at first use.
        conn = await asyncio.to_thread(_regen_build_conn, graphname, credentials)
        with run_usage.track_run(task_suffix, graphname) as usage:
            result = await run_func(graphname, conn)
        LogWriter.info(f"Completed ECC task: {task_key} -> {result}")
        return {"status": "completed", **result, "usage": usage.summary()}
    finally:
        running_tasks.pop(task_key, None)


@app.get("/{graphname}/graphrag/regenerate_embeddings")
async def regenerate_embeddings_endpoint(graphname: str, credentials=Depends(auth_credentials)):
    """Re-embed vertices missing an embedding (GML-2175). Targeted, not a full
    rebuild. Runs synchronously and returns {regenerated, skipped}."""
    from graphrag.regenerate import regenerate_embeddings
    return await _run_regen(graphname, credentials, "regenerate_embeddings", regenerate_embeddings)


@app.get("/{graphname}/graphrag/regenerate_summaries")
async def regenerate_summaries_endpoint(graphname: str, credentials=Depends(auth_credentials)):
    """Re-summarize communities with placeholder/empty descriptions and re-embed
    (GML-2176). Targeted, not a full rebuild. Returns {resummarized, skipped}."""
    from graphrag.regenerate import regenerate_summaries
    return await _run_regen(graphname, credentials, "regenerate_summaries", regenerate_summaries)


@app.get("/{graphname}/graphrag/move_heading_paths")
async def move_heading_paths_endpoint(graphname: str, credentials=Depends(auth_credentials)):
    """Move chunk breadcrumbs from the chunk text to heading_path (GML-2369).
    Returns {moved, unchanged, not_matched}."""
    from graphrag.regenerate import move_heading_paths
    return await _run_regen(graphname, credentials, "move_heading_paths", move_heading_paths)


@app.get("/{graphname}/graphrag/regenerate_chunk_summaries")
async def regenerate_chunk_summaries_endpoint(graphname: str, credentials=Depends(auth_credentials)):
    """Generate summaries for chunks without one and re-embed them (GML-2369).
    Returns {summarized, skipped}."""
    from graphrag.regenerate import regenerate_chunk_summaries
    return await _run_regen(graphname, credentials, "regenerate_chunk_summaries", regenerate_chunk_summaries)
