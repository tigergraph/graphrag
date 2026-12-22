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

import asyncio
import base64
import copy
import hashlib
import json
import logging
import os
import re
import shutil
import threading
import urllib.parse
import time
import traceback
import uuid
from typing import Annotated
from urllib.parse import quote

import asyncer
import httpx
import requests
from agent.agent import TigerGraphAgent, make_agent
from agent.Q import DONE
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Body,
    Depends,
    File,
    Header,
    HTTPException,
    Path,
    Request,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.security import HTTPBasicCredentials
from pyTigerGraph import TigerGraphConnection
from pyTigerGraph.common.exception import TigerGraphException
from tools.validation_utils import MapQuestionToSchemaException

from common.config import db_config, graphrag_config, embedding_service, llm_config, service_status, get_chat_config, get_completion_config, get_embedding_config, get_multimodal_config, validate_graphname, get_llm_service, resolve_llm_services, get_use_cypher, use_cypher_default
from common.db.connections import get_db_connection_pwd_manual
from common.db import schema_utils as schema_utils_mod
from common.utils import graph_docs, run_usage
from common.db import schema_extraction as schema_extraction_mod
from common.utils.text_extractors import (
    ExtractionError,
    TextExtractor,
    describe_failures,
    failed_extractions,
)
from common.logs.log import req_id_cv
from common.logs.logwriter import LogWriter
from common.utils.user_messages import NO_ANSWER
from common.metrics.prometheus_metrics import metrics as pmetrics
from common.metrics.tg_proxy import TigerGraphConnectionProxy
from common.utils.graph_locks import acquire_graph_lock, release_graph_lock, acquire_rebuild_lock, release_rebuild_lock, get_rebuilding_graph, get_current_operation

# Cache the last successful ECC status response per graph so the UI
# still sees started_at and stage when ECC is too busy to respond.
_last_ecc_status_cache: dict = {}
from supportai import supportai
from common.py_schemas.schemas import (
    AgentProgess,
    CreateIngestConfig,
    GraphRAGResponse,
    LoadingInfo,
    Message,
    ResponseType,
    Role,
)

logger = logging.getLogger(__name__)

TRACE_LOGS_DIR = os.environ.get("TRACE_LOGS_DIR", "/code/trace_logs")


def _cleanup_old_traces(max_age_days: int = 30):
    """Delete trace log files older than max_age_days."""
    try:
        cutoff = time.time() - (max_age_days * 86400)
        for filename in os.listdir(TRACE_LOGS_DIR):
            if not filename.endswith(".json"):
                continue
            filepath = os.path.join(TRACE_LOGS_DIR, filename)
            if os.path.getmtime(filepath) < cutoff:
                os.remove(filepath)
    except Exception:
        logger.warning("Failed to clean up old trace logs", exc_info=True)


def _save_trace_log(message_id: str, conversation_id: str, user_query: str, resp: GraphRAGResponse, elapsed: float, username: str):
    try:
        if not isinstance(message_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", message_id):
            logger.warning("Refusing to save trace log: invalid message_id %r", message_id)
            return
        if not isinstance(username, str) or not username:
            # Without an owner we cannot enforce per-user access on read, so refuse to save.
            logger.warning("Refusing to save trace log for %r: missing username", message_id)
            return

        os.makedirs(TRACE_LOGS_DIR, exist_ok=True)
        base_dir = os.path.abspath(TRACE_LOGS_DIR)
        filepath = os.path.abspath(os.path.join(base_dir, f"{message_id}.json"))
        if os.path.commonpath([base_dir, filepath]) != base_dir:
            logger.warning("Refusing to save trace log: path escapes TRACE_LOGS_DIR for %r", message_id)
            return

        _cleanup_old_traces()

        # Strip chunk text from query_sources to keep trace files small.
        # final_retrieval contains the full text of every retrieved chunk.
        query_sources = dict(resp.query_sources) if resp.query_sources else {}
        result = query_sources.get("result")
        if isinstance(result, dict) and "final_retrieval" in result:
            result = {k: v for k, v in result.items() if k != "final_retrieval"}
            query_sources = {**query_sources, "result": result}

        # The error that stopped the answer goes into the trace log only
        # (superuser- and owner-gated), never into the chat response.
        error = getattr(resp, "_error", None)
        if error:
            query_sources["agent_steps"] = list(query_sources.get("agent_steps") or []) + [{
                "node": "error", "kind": "error", "duration_s": 0,
                "input": {"question": user_query},
                "output": {"error": error},
            }]

        trace_data = {
            "message_id": message_id,
            "error": error,
            "conversation_id": conversation_id,
            "username": username,
            "user_query": user_query,
            "response_time": elapsed,
            "response_type": resp.response_type,
            "answered_question": resp.answered_question,
            "query_sources": query_sources,
            "natural_language_response": resp.natural_language_response,
            "timestamp": time.time(),
        }
        with open(filepath, "w") as f:
            json.dump(trace_data, f, default=str)
    except Exception:
        logger.warning(f"Failed to save trace log for message {message_id}", exc_info=True)

# Validated graph name path parameter — rejects path traversal characters
ValidGraphName = Annotated[str, Path(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]

route_prefix = "/ui"  # APIRouter's prefix doesn't work with the websocket, so it has to be done here
router = APIRouter(tags=["UI"])
llm_config_lock = asyncio.Lock()

# Cache for user role lookups (avoids repeated GSQL calls)
# Key: (username, password_hash) -> (timestamp, (global_roles, graph_roles))
_role_cache: dict[tuple[str, str], tuple[float, tuple[list[str], dict[str, list[str]]]]] = {}
_role_cache_lock = threading.Lock()
# Role changes (granting/revoking TG roles) are infrequent operator
# actions, and the cache key already includes a password hash so credential
# changes are picked up immediately. Match the UI idle timeout (1 hour) —
# past that point the user gets logged out anyway and the next sign-in
# refreshes roles. Increase if your operator workflows can wait longer.
_ROLE_CACHE_TTL = 60 * 60  # seconds (1 hour)

def _normalize_roles(raw_roles: str) -> list[str]:
    cleaned = re.sub(r"[\[\]]", "", raw_roles).strip()
    if not cleaned or cleaned.lower() == "none":
        return []
    return [r.strip().lower() for r in re.split(r"[,\s]+", cleaned) if r.strip()]


def _parse_user_roles_detail(user_info: str) -> tuple[list[str], dict[str, list[str]], str]:
    """Parse ``SHOW USER`` output into ``(global_roles, graph_roles,
    current_user)`` for the user who ran it.

    TigerGraph lists every user, with ``*`` before the caller, only for a
    superuser. Any other user gets one block, their own, without the ``*``.
    The caller's block is therefore the ``*`` block, or else the only block.
    When neither exists the caller is unknown and the result is empty.
    """
    blocks: list[tuple[bool, str, list[str], dict[str, list[str]]]] = []
    current = None
    for line in user_info.splitlines():
        line_stripped = line.strip()
        # ``*`` marks the caller, ``-`` any other user.
        match = re.match(
            r"^([\*\-])?\s*-?\s*(?:Name|User Name|User)\s*:\s*(.+)$",
            line_stripped,
            re.IGNORECASE,
        )
        if match:
            current = (match.group(1) == "*", match.group(2).strip(), [], {})
            blocks.append(current)
            continue
        if current is None:
            continue

        roles_match = re.match(
            r"^[\*\-]?\s*\-?\s*(Global Roles|Roles)\s*:\s*(.+)$",
            line_stripped,
            re.IGNORECASE,
        )
        if roles_match:
            current[2].extend(_normalize_roles(roles_match.group(2)))
            continue

        graph_roles_match = re.match(
            r"^[\*\-]?\s*\-?\s*Graph\s+'([^']+)'\s+Roles\s*:\s*(.+)$",
            line_stripped,
            re.IGNORECASE,
        )
        if graph_roles_match:
            roles = _normalize_roles(graph_roles_match.group(2))
            if roles:
                current[3][graph_roles_match.group(1).strip()] = roles

    own = [b for b in blocks if b[0]] or blocks
    if len(own) != 1:
        return [], {}, ""
    _, current_user, global_roles, graph_roles = own[0]
    return global_roles, graph_roles, current_user


def _parse_user_roles(user_info: str, username: str = "") -> list[str]:
    # ``username`` kept for back-compat; the parser now resolves the
    # active user from SHOW USER's ``*`` marker.
    global_roles, _, _ = _parse_user_roles_detail(user_info)
    return global_roles

def _get_user_role_details(
    username: str, password: str
) -> tuple[list[str], dict[str, list[str]], str]:
    """Get user roles + resolved username with a short TTL cache.

    Returns ``(global_roles, graph_roles, resolved_username)`` where
    ``resolved_username`` is the user TG marks as current in ``SHOW
    USER`` output. For sentinel logins (e.g. ``__GSQL__secret``) this
    is the secret's owner; for classic user/password logins it matches
    the input.
    """
    # Use the full SHA-256 hex (64 chars). Token logins share the
    # ``_UI_TOKEN_SENTINEL`` username, so the hash is the only thing
    # distinguishing one token from another in the cache key — a
    # truncated hash would let two distinct tokens whose hash prefixes
    # collide serve each other's cached roles.
    pwd_hash = hashlib.sha256(password.encode()).hexdigest()
    cache_key = (username, pwd_hash)
    now = time.time()

    with _role_cache_lock:
        cached = _role_cache.get(cache_key)
        if cached and (now - cached[0]) < _ROLE_CACHE_TTL:
            return cached[1]

    # Mirror the auth() dispatch — API-token logins build the
    # connection with ``apiToken``; secret logins
    # (``__GSQL__secret``) and classic user/password both go through
    # the username/password slots (pyTigerGraph routes the secret
    # case natively).
    connection_kwargs = {
        "host": db_config.get("hostname"),
        "graphname": "",
    }
    if db_config.get("gsPort") is not None:
        connection_kwargs["gsPort"] = db_config["gsPort"]
    if db_config.get("restppPort") is not None:
        connection_kwargs["restppPort"] = db_config["restppPort"]

    if username == _UI_TOKEN_SENTINEL:
        conn = TigerGraphConnection(
            **connection_kwargs,
            apiToken=password,
        )
    else:
        conn = TigerGraphConnection(
            **connection_kwargs,
            username=username,
            password=password,
        )

    # Transient GSQL hiccups when the role-cache TTL expires were
    # surfacing as 403 "Unable to verify user roles" banners on the
    # config pages. Retry once with a short backoff before giving up —
    # the next attempt usually succeeds when the blip is over.
    last_exc: Exception | None = None
    for attempt in range(2):
        try:
            user_info = conn.gsql("SHOW USER")
            roles, graph_roles, resolved = _parse_user_roles_detail(user_info)
            if not resolved and not _is_shared_login_name(username):
                resolved = username
            result = (roles, graph_roles, resolved)
            with _role_cache_lock:
                _role_cache[cache_key] = (now, result)
            return result
        except Exception as exc:
            last_exc = exc
            if attempt == 0:
                time.sleep(0.5)
    assert last_exc is not None
    raise last_exc


def _get_user_roles(username: str, password: str) -> list[str]:
    global_roles, _, _ = _get_user_role_details(username, password)
    return global_roles


def _is_shared_login_name(username: str) -> bool:
    """Every secret login sends the same user name, and so does every API
    token, so such a name never identifies a user."""
    return username == _UI_TOKEN_SENTINEL or username.startswith("__GSQL__")


def _caller_name(username: str, password: str) -> str:
    """The caller's TigerGraph user name, or "" when it is not known.

    The name typed at a password login was checked with that password, so it
    can stand in when the lookup fails; a shared login name never can."""
    try:
        resolved = _get_user_role_details(username, password)[2]
    except Exception:
        resolved = ""
    if resolved or _is_shared_login_name(username):
        return resolved
    return username

def _require_roles(credentials: HTTPBasicCredentials, allowed_roles: set[str]) -> list[str]:
    try:
        roles = _get_user_roles(credentials.username, credentials.password)
    except Exception as e:
        logger.error(f"Failed to resolve user roles: {e}")
        raise HTTPException(status_code=403, detail="Unable to verify user roles.")
    if not any(role in allowed_roles for role in roles):
        raise HTTPException(status_code=403, detail="Insufficient permissions.")
    return roles


def _create_embedding_service(provider: str, config: dict):
    from common.embeddings.embedding_services import (
        OpenAI_Embedding, AzureOpenAI_Ada002, GenAI_Embedding,
        VertexAI_PaLM_Embedding, AWS_Bedrock_Embedding, Ollama_Embedding
    )
    providers = {
        "openai": OpenAI_Embedding,
        "azure": AzureOpenAI_Ada002,
        "genai": GenAI_Embedding,
        "vertexai": VertexAI_PaLM_Embedding,
        "bedrock": AWS_Bedrock_Embedding,
        "ollama": Ollama_Embedding,
    }
    cls = providers.get(provider.lower())
    return cls(config) if cls else None


def _require_prompt_access(credentials: HTTPBasicCredentials, graphname: str | None) -> str:
    """
    Check if user can access prompts. Returns access level: 'full' or 'chatbot_only'.
    Raises 403 for globalobserver or any user without sufficient access.
    - superuser / globaldesigner  → 'full'   (can edit all prompts)
    - graph admin on graphname    → 'chatbot_only'  (can only edit chatbot_response)
    """
    if graphname:
        validate_graphname(graphname)
    try:
        global_roles, graph_roles, _ = _get_user_role_details(credentials.username, credentials.password)
    except Exception as e:
        logger.error(f"Failed to resolve user roles: {e}")
        raise HTTPException(status_code=403, detail="Unable to verify user roles.")
    if any(role in {"superuser", "globaldesigner"} for role in global_roles):
        return "full"
    if graphname and any(role in {"admin"} for role in graph_roles.get(graphname, [])):
        return "chatbot_only"
    raise HTTPException(status_code=403, detail="Insufficient permissions.")


def _resolve_llm_config_access(
    credentials: HTTPBasicCredentials, graphname: str | None
) -> str:
    if graphname:
        validate_graphname(graphname)
    try:
        global_roles, graph_roles, _ = _get_user_role_details(
            credentials.username, credentials.password
        )
    except Exception as e:
        logger.error(f"Failed to resolve user roles: {e}")
        raise HTTPException(status_code=403, detail="Unable to verify user roles.")

    if any(role in {"superuser", "globaldesigner"} for role in global_roles):
        return "full"
    if graphname:
        roles_for_graph = graph_roles.get(graphname, [])
        if any(role in {"admin"} for role in roles_for_graph):
            return "chatbot_only"
    raise HTTPException(status_code=403, detail="Insufficient permissions.")

# Roles that manage the documents of every graph.
_DOCUMENT_ADMIN_GLOBAL_ROLES = {"superuser", "globaldesigner"}


def _is_document_admin(global_roles, graph_roles: dict, graphname: str) -> bool:
    """A superuser or globaldesigner manages the documents of all graphs; a
    user with the admin role on a graph manages that graph's documents."""
    if any(r in _DOCUMENT_ADMIN_GLOBAL_ROLES for r in (global_roles or [])):
        return True
    return "admin" in [r.lower() for r in (graph_roles or {}).get(graphname, [])]


def _require_document_admin(credentials: HTTPBasicCredentials, graphname: str,
                            action: str = "manage its documents") -> None:
    """Raise 403 unless the user is an admin of ``graphname``: a superuser, a
    globaldesigner, or a user with the admin role on the graph."""
    validate_graphname(graphname)
    try:
        global_roles, graph_roles, _ = _get_user_role_details(
            credentials.username, credentials.password
        )
    except Exception as e:
        logger.error(f"Failed to resolve user roles: {e}")
        raise HTTPException(status_code=403, detail="Unable to verify user roles.")
    if not _is_document_admin(global_roles, graph_roles, graphname):
        raise HTTPException(
            status_code=403,
            detail=f"Only an admin of graph '{graphname}' can {action}.",
        )


def _ecc_jobs_running(graphs: list[str], auth_header: str) -> bool:
    if not graphs:
        return False
    ecc_base = graphrag_config.get("ecc", "http://graphrag-ecc:8001")
    for graphname in graphs:
        try:
            status_url = f"{ecc_base}/{graphname}/graphrag/rebuild_status"
            response = httpx.get(
                status_url,
                headers={"Authorization": auth_header},
                timeout=5.0,
            )
            if response.status_code == 200:
                payload = response.json()
                if payload.get("is_running"):
                    return True
        except Exception as e:
            logger.warning(f"ECC status check failed for {graphname}: {e}")
            continue
    return False


_UI_TOKEN_SENTINEL = "__graphrag_token__"


def _parse_auth_header(authorization: str | None) -> HTTPBasicCredentials:
    """Parse an ``Authorization`` header value into ``HTTPBasicCredentials``.

    ``Basic <b64>`` decodes to the real username/password pair.
    ``Bearer <token>`` is mapped to a synthetic
    ``(_UI_TOKEN_SENTINEL, token)`` pair so downstream code that already
    dispatches on the sentinel for API-token logins keeps working
    unchanged.
    """
    if not authorization:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Authorization header",
            headers={"WWW-Authenticate": "Basic"},
        )
    try:
        scheme, _, value = authorization.partition(" ")
    except Exception:
        scheme, value = "", ""
    scheme = scheme.strip().lower()
    value = value.strip()
    if scheme == "basic" and value:
        try:
            decoded = base64.b64decode(value).decode()
        except Exception:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Malformed Basic credentials",
                headers={"WWW-Authenticate": "Basic"},
            )
        # RFC 7617: Basic payload MUST be ``user-id ":" password``. Reject
        # payloads with no colon outright — partition silently produces an
        # empty password otherwise, which would turn a malformed header
        # into an empty-password login attempt.
        if ":" not in decoded:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Malformed Basic credentials",
                headers={"WWW-Authenticate": "Basic"},
            )
        username, _, password = decoded.partition(":")
        return HTTPBasicCredentials(username=username, password=password)
    if scheme == "bearer" and value:
        return HTTPBasicCredentials(username=_UI_TOKEN_SENTINEL, password=value)
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Unsupported Authorization scheme",
        headers={"WWW-Authenticate": "Basic"},
    )


def _path_part(value: str) -> str:
    """``value`` as one segment of a chat-history URL path."""
    return urllib.parse.quote(str(value), safe="")


def _chat_history_auth_header(creds: HTTPBasicCredentials) -> str:
    """The Authorization header for chat-history: the user's own sign-in
    (password, secret or API token). chat-history checks it with TigerGraph
    and stores the conversations under the user TigerGraph names."""
    return _ecc_auth_header(creds)


CHAT_HISTORY_LOCKED = "Chat history is locked. An admin must provide the encryption key."


def _encrypted_message(message: Message) -> dict:
    """The message as sent to chat-history, with its text encrypted."""
    import data_encryption
    from data_encryption.chat_crypto import encrypt_message
    return encrypt_message(data_encryption.manager(), message.model_dump())


def _decrypted(data):
    """A chat-history response with its message text decrypted (423 if the
    chat history is locked)."""
    import data_encryption
    from data_encryption.chat_crypto import decrypt_messages
    try:
        return decrypt_messages(data_encryption.manager(), data)
    except data_encryption.Locked:
        raise HTTPException(status_code=423, detail=CHAT_HISTORY_LOCKED)


def _ecc_auth_header(creds: HTTPBasicCredentials) -> str:
    """Build the Authorization header used when forwarding to ECC.

    API-token logins arrive as the ``__graphrag_token__`` sentinel;
    forward them as ``Bearer <token>`` since ECC connects with the
    token directly. Classic user/password and ``__GSQL__secret`` logins
    forward as Basic, which ECC / pyTigerGraph handle natively.
    """
    if creds.username == _UI_TOKEN_SENTINEL:
        return f"Bearer {creds.password}"
    encoded = base64.b64encode(
        f"{creds.username}:{creds.password}".encode()
    ).decode()
    return f"Basic {encoded}"


def auth(usr: str, password: str, conn=None) -> tuple[list[str], TigerGraphConnection]:
    if conn is None:
        # Three Basic-auth shapes share the wire:
        #   * regular ``user:password`` → classic mode
        #   * ``__graphrag_token__:<jwt>`` → API token mode; pass the
        #     token to pyTigerGraph as ``apiToken``
        #   * ``__GSQL__secret:<secret>`` → TigerGraph's native secret
        #     convention; pyTigerGraph already understands it when sent
        #     as plain username/password, so no special handling here.
        connection_kwargs = {
            "host": db_config["hostname"],
            "graphname": "",
        }
        if db_config.get("gsPort") is not None:
            connection_kwargs["gsPort"] = db_config["gsPort"]
        if db_config.get("restppPort") is not None:
            connection_kwargs["restppPort"] = db_config["restppPort"]

        if usr == _UI_TOKEN_SENTINEL:
            conn = TigerGraphConnection(
                **connection_kwargs,
                apiToken=password,
            )
        else:
            conn = TigerGraphConnection(
                **connection_kwargs,
                username=usr,
                password=password,
            )

    try:
        graph_list = conn.listGraphs()
        graphs = [g["graphName"] for g in graph_list if "graphName" in g]

    except requests.exceptions.HTTPError as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
        )
    except TigerGraphException as e:
        # pyTigerGraph wraps auth rejections as a TigerGraphException
        # ("Authentication failed.", ...) rather than HTTPError. Convert
        # that class explicitly so the client sees a clean 401, not a
        # generic 500.
        msg = (str(e.args[0]) if e.args else str(e)).lower()
        if "authentic" in msg or "token" in msg or "password" in msg:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication failed",
            )
        # TigerGraph refuses the sign-in while a schema change or another
        # catalog command runs. The user stays signed in and can retry.
        if "lock" in msg and ("catalog" in msg or "another command" in msg):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="TigerGraph is busy with another change. Try again shortly.",
                headers={"Retry-After": "10"},
            )
        if "permission" not in msg and "privilege" not in msg:
            raise
        # Listing the graphs needs a global privilege. A user with roles on
        # single graphs only is signed in and gets the graphs of those roles.
        try:
            _, graph_roles, _ = _get_user_role_details(usr, password)
        except Exception:
            graph_roles = {}
        if not graph_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="The user has no role on any graph.",
            )
        graphs = sorted(graph_roles)
    except Exception as e:
        raise e
    return graphs, conn


def ws_basic_auth(auth_info: str, graphname=None):
    """Authenticate a WebSocket / internal call from a raw Authorization
    header value (``Basic <b64>`` or ``Bearer <token>``).
    """
    creds = _parse_auth_header(auth_info)
    if creds.username == _UI_TOKEN_SENTINEL:
        # API-token logins: build a TG connection directly with the
        # token; ``get_db_connection_pwd_manual`` only handles
        # username/password. Mirror the customizeHeader + Proxy wrap
        # used by the password path so downstream code that depends on
        # proxy-only attributes (e.g. version checks) works the same
        # for token logins.
        raw_conn = TigerGraphConnection(
            host=db_config["hostname"],
            graphname=graphname or "",
            apiToken=creds.password,
            restppPort=db_config.get("restppPort", "9000"),
            gsPort=db_config.get("gsPort", "14240"),
        )
        raw_conn.customizeHeader(
            timeout=db_config.get("default_timeout", 60) * 1000,
            responseSize=5000000,
        )
        conn = TigerGraphConnectionProxy(raw_conn, auth_mode="token")
    else:
        conn = get_db_connection_pwd_manual(
            graphname, creds.username, creds.password
        )
    return auth(creds.username, creds.password, conn)


def ui_creds(
    authorization: Annotated[str | None, Header()] = None,
) -> HTTPBasicCredentials:
    """Parse ``Authorization`` (Basic or Bearer) into
    ``HTTPBasicCredentials`` without contacting TigerGraph. Used by
    endpoints that only need the caller's identity.
    """
    return _parse_auth_header(authorization)


def ui_basic_auth(
    creds: Annotated[HTTPBasicCredentials, Depends(ui_creds)],
) -> tuple[list[str], HTTPBasicCredentials]:
    """
    1) Try authenticating with DB.
    2) Get list of graphs user has access to
    """
    graphs = auth(creds.username, creds.password)[0]
    return graphs, creds


@router.post(f"{route_prefix}/ui-login")
def login(auth: Annotated[list[str], Depends(ui_basic_auth)]):
    graphs = auth[0]
    creds = auth[1]
    # Fetch roles + resolved username at login so the frontend doesn't
    # need separate /roles or /whoami calls. ``resolved`` differs from
    # ``creds.username`` only when the caller logged in via a sentinel
    # (e.g. ``__GSQL__secret``), in which case ``resolved`` is the
    # user the secret belongs to.
    try:
        global_roles, graph_roles, resolved = _get_user_role_details(
            creds.username, creds.password
        )
    except Exception as e:
        logger.warning(f"Failed to fetch roles at login: {e}")
        global_roles, graph_roles = [], {}
        resolved = "" if _is_shared_login_name(creds.username) else creds.username
    return {
        "graphs": graphs,
        "roles": global_roles,
        "graph_roles": graph_roles,
        "username": resolved,
    }


def _read_local_version(component: str) -> dict:
    """Read the ``/code/VERSION`` (repo-root file copied into image)
    and ``/code/BUILD_DATE`` (stamped at image build time).
    """
    def _safe_read(path: str) -> str:
        try:
            with open(path) as f:
                return f.read().strip()
        except Exception:
            return "unknown"

    return {
        "component": component,
        "version": _safe_read("/code/VERSION"),
        "build_date": _safe_read("/code/BUILD_DATE"),
    }


def _unknown_version(component: str) -> dict:
    return {"component": component, "version": "unknown", "build_date": "unknown"}


def _coerce_version_payload(payload, component: str) -> dict:
    """Return a payload shaped like ``_unknown_version`` regardless of
    what a remote ``/version`` endpoint actually sent. A malformed or
    compromised response (non-dict, missing keys, non-string values)
    falls back to the unknown shape so clients always see the same
    schema.
    """
    if not isinstance(payload, dict):
        return _unknown_version(component)
    result = _unknown_version(component)
    for key in ("component", "version", "build_date"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            result[key] = value
    return result


@router.get(f"{route_prefix}/version")
def get_version():
    """Return image-build version info for all running components.

    The graphrag container reads its own ``/code/VERSION`` directly;
    ``ecc`` and ``graphrag-ui`` are fetched over the network so this
    one call surfaces every component a UI client cares about.
    Unreachable components return ``unknown`` rather than failing the
    whole call.
    """
    graphrag_version = _read_local_version("graphrag")

    ecc_base = graphrag_config.get("ecc", "http://graphrag-ecc:8001")
    try:
        ecc_resp = httpx.get(f"{ecc_base}/version", timeout=5.0)
        if ecc_resp.status_code == 200:
            ecc_version = _coerce_version_payload(ecc_resp.json(), "graphrag-ecc")
        else:
            ecc_version = _unknown_version("graphrag-ecc")
    except Exception:
        ecc_version = _unknown_version("graphrag-ecc")

    ui_version = _unknown_version("graphrag-ui")
    try:
        # ``serve`` exposes static files at port 3000 inside the
        # compose network; fall through quietly if it isn't reachable
        # (e.g. running graphrag in isolation).
        ui_resp = httpx.get("http://graphrag-ui:3000/version.json", timeout=5.0)
        if ui_resp.status_code == 200:
            ui_version = _coerce_version_payload(ui_resp.json(), "graphrag-ui")
    except Exception:
        pass

    return {
        "graphrag": graphrag_version,
        "graphrag_ecc": ecc_version,
        "graphrag_ui": ui_version,
    }


@router.get(f"{route_prefix}/admin/embedding_store_status")
def embedding_store_status(
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    """Return the current vector-store status without re-running init.
    Used by the Graph Database Config page to poll status; only routed
    through nginx's ``/ui/`` path so the UI can reach it.
    """
    _require_roles(creds[1], {"superuser", "globaldesigner"})
    return service_status["embedding_store"]


@router.post(f"{route_prefix}/admin/retry_embedding_store")
def retry_embedding_store_now(
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    """Re-run the embedding-store init right now. Use after fixing the
    underlying issue (e.g. TigerGraph just came back up) instead of
    waiting for the background retry loop to wake.

    Restricted to superuser / globaldesigner — the call holds the
    request thread while the init runs (typically <1s when TG is
    reachable, longer if it isn't).
    """
    _require_roles(creds[1], {"superuser", "globaldesigner"})
    from common.config import _init_embedding_store, _embedding_store_ready
    _embedding_store_ready.clear()
    _init_embedding_store()
    return service_status["embedding_store"]


@router.get(f"{route_prefix}/list_graphs")
def list_graphs(auth: Annotated[list[str], Depends(ui_basic_auth)]):
    """Return the live list of graphs the authenticated user has access
    to. UI clients call this on mount to refresh their cached graph
    list, so a graph created or initialized after login (or during a
    session where the init request failed client-side but succeeded
    server-side) becomes visible without re-login.
    """
    return {"graphs": auth[0]}


@router.get(f"{route_prefix}/schema_reserved_names")
def schema_reserved_names(
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    """Return name sets the UI uses to reject suggested types up-front
    in the Initialize Graph dialog. The downstream parser silently
    drops these anyway, but inline rejection gives the user a clear
    reason instead of a confusing "type didn't appear in the draft".

    Returns three lists:
      * ``gsql_keywords``           — GSQL reserved words (sourced from
        pyTigerGraph). Naming a vertex/edge type after one would crash
        the schema-change job.
      * ``structural_vertex_types`` — GraphRAG always-present vertex
        types (Document, DocumentChunk, Entity, ...).
      * ``structural_edge_types``   — GraphRAG always-present edge
        types (HAS_CONTENT, CONTAINS_ENTITY, ...).
    """
    return {
        "gsql_keywords": sorted(schema_utils_mod.get_gsql_reserved_words()),
        "structural_vertex_types": sorted(
            schema_utils_mod.GRAPHRAG_STRUCTURAL_VERTEX_TYPES
        ),
        "structural_edge_types": sorted(
            schema_utils_mod.GRAPHRAG_STRUCTURAL_EDGE_TYPES
        ),
    }


@router.post(f"{route_prefix}/feedback")
def add_feedback(
    message: Message,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    creds = creds[1]
    import data_encryption
    try:
        payload = _encrypted_message(message)
    except data_encryption.Locked:
        raise HTTPException(status_code=423, detail=CHAT_HISTORY_LOCKED)
    try:
        res = httpx.post(
            f"{graphrag_config['chat_history_api']}/conversation",
            json=payload,
            headers={"Authorization": _chat_history_auth_header(creds)},
        )
        res.raise_for_status()
    except Exception as e:
        exc = traceback.format_exc()
        logger.debug_pii(
            f"/ui/feedback request_id={req_id_cv.get()} Exception Trace:\n{exc}"
        )
        raise e

    return {"message": "feedback saved", "message_id": message.message_id}


@router.get(route_prefix + "/trace/{message_id}")
def get_trace_log(
    message_id: str,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    # Trace logs contain user queries (potentially PII), full LLM responses,
    # internal cypher, schema mappings, and per-call cost.
    # Two layers of access control:
    #   1. Role: must be a superuser.
    #   2. Ownership: must be the user who originated the trace.
    # This prevents cross-user disclosure even between superusers.
    _require_roles(creds[1], {"superuser"})

    if not re.fullmatch(r"[A-Za-z0-9_-]+", message_id):
        raise HTTPException(status_code=400, detail="Invalid message_id")
    base_dir = os.path.abspath(TRACE_LOGS_DIR)
    filepath = os.path.abspath(os.path.join(base_dir, f"{message_id}.json"))
    if os.path.commonpath([base_dir, filepath]) != base_dir:
        raise HTTPException(status_code=400, detail="Invalid message_id")
    if not os.path.exists(filepath):
        raise HTTPException(status_code=404, detail="Trace log not found")

    try:
        with open(filepath, "r") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        logger.warning("Failed to read trace log %r", message_id, exc_info=True)
        raise HTTPException(status_code=404, detail="Trace log not found")

    # Per-user segregation. Legacy files (saved before this fix) have no
    # "username" field and therefore can't pass this check — they will 404
    # for everyone and age out via the existing 30-day cleanup.
    # Compare against the TG-resolved username so sentinel logins (e.g.
    # ``__GSQL__secret``) can still read their own traces.
    owner = data.get("username")
    resolved = _caller_name(creds[1].username, creds[1].password)
    if not resolved or owner != resolved:
        logger.warning(
            "User %r (resolved=%r) attempted to read trace owned by %r (message_id=%s)",
            creds[1].username, resolved, owner, message_id,
        )
        raise HTTPException(status_code=404, detail="Trace log not found")

    return data



@router.post(route_prefix + "/{graphname}/create_graph")
def create_graph(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    """
    Create a new TigerGraph knowledge graph.
    This creates an empty graph with the specified name.
    Uses HTTP Basic Authentication to get credentials and create a connection.
    """
    try:
        # Extract credentials from the dependency (same pattern as other endpoints)
        creds = creds[1]
        auth = "Basic " + base64.b64encode(
            f"{creds.username}:{creds.password}".encode()
        ).decode()
        _, conn = ws_basic_auth(auth, graphname)

        # Create the graph using GSQL
        LogWriter.info(f"Creating graph: {graphname}")
        create_query = f"CREATE GRAPH {graphname}()"
        result = conn.gsql(create_query)

        LogWriter.info(f"Graph creation result: {result}")
        return {
            "status": "success",
            "message": f"Graph '{graphname}' created successfully",
            "graphname": graphname,
            "details": result
        }

    except Exception as e:
        LogWriter.error(f"Error creating graph {graphname}: {str(e)}")
        if "conflicts" in str(e).lower() or "existing graph" in str(e).lower():
            return {
                "status": "error",
                "message": f"Graph '{graphname}' already exists",
                "details": str(e)
            }
        else:
            return {
                "status": "error",
                "message": f"Failed to create graph '{graphname}': {str(e)}",
                "details": str(e)
            }


# Per-graph init state store. Init runs as a BackgroundTask so the
# HTTP request returns immediately; clients poll /initialize_status
# for progress / completion. Avoids browser timeouts on long inits
# (TG schema-change + retriever installs can run for 10+ minutes).
_init_state: dict[str, dict] = {}
_init_state_lock = threading.Lock()


def _set_init_state(graphname: str, **fields) -> None:
    with _init_state_lock:
        cur = _init_state.get(graphname, {})
        cur.update(fields)
        _init_state[graphname] = cur


def _get_init_state(graphname: str) -> dict:
    with _init_state_lock:
        return dict(_init_state.get(graphname, {"state": "unknown"}))


def _try_reserve_init(graphname: str) -> str | None:
    """Atomically transition the graph into the ``queued`` state. Returns
    ``None`` on success; returns the existing state string when another
    request has already reserved or is running the init. Combines the
    in-progress check and the queued-state set under the same lock so
    concurrent ``POST /initialize_graph`` requests for the same graph
    can't both pass the gate and enqueue duplicate background jobs.
    """
    with _init_state_lock:
        cur = _init_state.get(graphname, {"state": "unknown"})
        if cur.get("state") in {"queued", "running"}:
            return cur.get("state")
        _init_state[graphname] = {
            "state": "queued",
            "message": "Initialization queued",
            "started_at": time.time(),
            "completed_at": None,
            "result": None,
            "error": None,
        }
        return None


def _build_proposal_from_live_schema(
    conn,
    vertex_descriptions: dict | None = None,
    edge_descriptions: dict | None = None,
):
    """Build a :class:`SchemaProposal` from the graph's current
    user-defined vertex/edge types, suitable for feeding into
    :func:`apply_proposal` on the ``use_existing_schema`` path.

    The proposal carries names + edge pairs and optionally
    user-supplied descriptions (collected by the Precheck dialog or
    seeded by the suggest-description LLM call). Diff against the live
    schema is a no-op; ``apply_proposal`` only installs retrievers and
    writes type metadata.
    """
    from common.db.schema_utils import (
        EdgeProposal,
        GRAPHRAG_STRUCTURAL_EDGE_TYPES,
        GRAPHRAG_STRUCTURAL_VERTEX_TYPES,
        SchemaProposal,
        VertexProposal,
        read_existing_schema,
    )
    structural_v = {t.casefold() for t in GRAPHRAG_STRUCTURAL_VERTEX_TYPES}
    structural_e = {t.casefold() for t in GRAPHRAG_STRUCTURAL_EDGE_TYPES}

    vd = vertex_descriptions or {}
    ed = edge_descriptions or {}

    existing = read_existing_schema(conn)
    vertices = [
        VertexProposal(name=v, description=(vd.get(v) or "").strip())
        for v in sorted(existing.vertex_types)
        if v.casefold() not in structural_v
    ]
    edges: list[EdgeProposal] = []
    for et, pairs in existing.edge_pairs.items():
        folded = et.casefold()
        if folded in structural_e or folded.startswith("reverse_"):
            continue
        edges.append(
            EdgeProposal(
                name=et,
                pairs=list(pairs),
                directed=et in existing.directed_edges,
                description=(ed.get(et) or "").strip(),
            )
        )
    return SchemaProposal(vertices=vertices, edges=edges)


def _check_init_eligibility(auth_header: str, graphname: str) -> dict:
    """Introspect *graphname* and categorize its current schema state.

    Returns a dict with key ``state`` set to one of:

    * ``"empty"`` — graph has no schema, or none of its existing types
      are GraphRAG structural or user-defined. Safe to initialize from
      scratch.
    * ``"structural_present"`` — graph already has one or more
      GraphRAG structural vertex/edge types. Caller must reject.
      ``structural_types`` lists the offending names.
    * ``"user_types_present"`` — graph has user-defined vertex/edge
      types (none structural). Lists in ``user_vertex_types`` and
      ``user_edge_types``. Caller decides whether to reject or adopt.

    Graphs that don't yet exist in TigerGraph behave like ``empty`` —
    ``getVertexTypes`` raises or returns empty for missing graphs, which
    we treat as "no schema yet".
    """
    from common.db.schema_utils import (
        GRAPHRAG_STRUCTURAL_VERTEX_TYPES,
        GRAPHRAG_STRUCTURAL_EDGE_TYPES,
    )
    structural_v = {t.casefold() for t in GRAPHRAG_STRUCTURAL_VERTEX_TYPES}
    structural_e = {t.casefold() for t in GRAPHRAG_STRUCTURAL_EDGE_TYPES}

    try:
        _, conn = ws_basic_auth(auth_header, graphname)
    except Exception:
        # Graph doesn't exist (or auth failed mid-flight); treat as empty
        # so the create_graph + init path handles it.
        return {"state": "empty"}

    try:
        vertex_types = list(conn.getVertexTypes() or [])
        edge_types = list(conn.getEdgeTypes() or [])
    except Exception:
        return {"state": "empty"}

    structural_hits: list[str] = []
    user_vts: list[str] = []
    for vt in vertex_types:
        if vt.casefold() in structural_v:
            structural_hits.append(vt)
        else:
            user_vts.append(vt)
    user_edges: list[str] = []
    for et in edge_types:
        folded = et.casefold()
        if folded in structural_e or folded.startswith("reverse_"):
            structural_hits.append(et)
        else:
            user_edges.append(et)

    if structural_hits:
        return {
            "state": "structural_present",
            "structural_types": sorted(set(structural_hits)),
        }
    if user_vts or user_edges:
        return {
            "state": "user_types_present",
            "user_vertex_types": sorted(user_vts),
            "user_edge_types": sorted(user_edges),
        }
    return {"state": "empty"}


@router.get(route_prefix + "/{graphname}/check_init_eligibility")
def check_init_eligibility(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    """Introspect *graphname* and return an init-eligibility verdict.

    Used by the Initialize Knowledge Graph dialog's *Precheck* button to
    surface the same categorization that ``POST /initialize_graph`` runs
    internally, without starting an init job.

    Response::

        {
          "state": "empty" | "user_types_present" | "structural_present",
          "structural_types": [...],          # present when state=structural_present
          "user_vertex_types": [...],         # present when state=user_types_present
          "user_edge_types": [...],           # present when state=user_types_present
          "user_edge_pairs": {edge: [[from, to], ...]}  # for description hints
        }
    """
    cred_obj = creds[1]
    auth_header = "Basic " + base64.b64encode(
        f"{cred_obj.username}:{cred_obj.password}".encode()
    ).decode()
    result = _check_init_eligibility(auth_header, graphname)
    # Include edge endpoint pairs so the UI can show "FILED_BY (Filing → Company)"
    # alongside each edge name in the description-edit dialog.
    if result.get("state") == "user_types_present" and result.get("user_edge_types"):
        try:
            _, conn = ws_basic_auth(auth_header, graphname)
            from common.db.schema_utils import read_existing_schema
            existing = read_existing_schema(conn)
            pairs_map: dict[str, list[list[str]]] = {}
            for et in result["user_edge_types"]:
                pairs = existing.edge_pairs.get(et, set())
                pairs_map[et] = [[s, t] for s, t in sorted(pairs)]
            result["user_edge_pairs"] = pairs_map
        except Exception:
            result["user_edge_pairs"] = {}
    return result


@router.post(route_prefix + "/{graphname}/suggest_type_descriptions")
def suggest_type_descriptions(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
    payload: Annotated[dict, Body(...)],
):
    """Call the completion LLM to suggest one-sentence descriptions for a
    set of vertex/edge type names.

    Request body::

        {
          "vertex_types": ["Company", "Person", ...],
          "edge_types":   [{"name": "FILED_BY", "from": "Filing", "to": "Company"}, ...]
        }

    Response::

        {
          "vertex_descriptions": {"Company": "...", "Person": "...", ...},
          "edge_descriptions":   {"FILED_BY": "...", ...}
        }

    Best-effort: on any LLM failure, the corresponding keys are empty
    strings so the dialog can still render an editable form.
    """
    _require_document_admin(creds[1], graphname, "set up its schema")
    from langchain_core.prompts import PromptTemplate
    from langchain_core.output_parsers import JsonOutputParser

    vertex_types = [
        str(v) for v in (payload.get("vertex_types") or [])
        if isinstance(v, str) and v
    ]
    edge_items = payload.get("edge_types") or []
    edges_brief: list[str] = []
    for e in edge_items:
        if not isinstance(e, dict):
            continue
        name = e.get("name")
        f = e.get("from") or ""
        t = e.get("to") or ""
        if not name:
            continue
        if f and t:
            edges_brief.append(f"{name} (FROM {f}, TO {t})")
        else:
            edges_brief.append(str(name))

    if not vertex_types and not edges_brief:
        return {"vertex_descriptions": {}, "edge_descriptions": {}}

    llm_service = get_llm_service(get_completion_config(graphname))
    prompt = PromptTemplate.from_template(
        "Given the following graph-schema type names from a domain knowledge "
        "graph, write a concise one-sentence description for each. Use plain "
        "English; describe what the type represents, not its attributes.\n\n"
        "Vertex types: {vertex_types}\n"
        "Edge types: {edge_types}\n\n"
        "Return JSON with this exact shape:\n"
        "{{\"vertex_descriptions\": {{\"<name>\": \"<one sentence>\"}}, "
        "\"edge_descriptions\": {{\"<name>\": \"<one sentence>\"}}}}\n"
    )
    try:
        parsed = llm_service.invoke_with_parser(
            prompt,
            JsonOutputParser(),
            {
                "vertex_types": ", ".join(vertex_types) or "(none)",
                "edge_types": ", ".join(edges_brief) or "(none)",
            },
            caller_name="suggest_type_descriptions",
        )
    except Exception as exc:
        LogWriter.warning(
            f"suggest_type_descriptions LLM call failed for {graphname}: {exc}"
        )
        return {
            "vertex_descriptions": {v: "" for v in vertex_types},
            "edge_descriptions": {
                (e.get("name") if isinstance(e, dict) else ""): ""
                for e in edge_items
            },
        }

    vds = parsed.get("vertex_descriptions") if isinstance(parsed, dict) else {}
    eds = parsed.get("edge_descriptions") if isinstance(parsed, dict) else {}
    return {
        "vertex_descriptions": {
            v: (vds.get(v) or "").strip() if isinstance(vds, dict) else ""
            for v in vertex_types
        },
        "edge_descriptions": {
            (e.get("name") if isinstance(e, dict) else ""): (
                (eds.get(e.get("name")) or "").strip()
                if isinstance(eds, dict) and isinstance(e, dict)
                else ""
            )
            for e in edge_items
        },
    }


def _get_domain_schema_for_render(conn, graphname: str):
    """Snapshot the live domain schema for templated-retriever rendering.

    Returns ``(domain_vts, domain_edges, include_entity, chunk_context)``
    sorted for deterministic rendering; ``chunk_context`` is true when
    DocumentChunk has the heading_path attribute. Returns empty lists on any
    failure — the caller falls back to comparing the unrendered template
    (acceptable for graphs without dynamic schema).
    """
    try:
        from common.db.schema_utils import read_existing_schema, is_structural_type
        from common.utils.chunk_context import schema_has_chunk_context
        chunk_context = schema_has_chunk_context(conn.getSchema(force=True))
        snapshot = read_existing_schema(conn)
        domain_vts = sorted(
            v for v in snapshot.vertex_types if not is_structural_type(v)
        )
        domain_edges = sorted(
            e for e in snapshot.edge_pairs.keys()
            if not is_structural_type(e) and not e.startswith("reverse_")
        )
        # Repair renders the retrievers the way setup installs them.
        from common.config import graphrag_config
        from common.db.retriever_render import resolve_include_entity
        include_entity = resolve_include_entity(
            graphrag_config.get, has_domain_schema=bool(domain_vts),
        )
        return domain_vts, domain_edges, include_entity, chunk_context
    except Exception as e:
        logger.warning(
            f"_get_domain_schema_for_render({graphname}) failed: {e}; "
            f"templated retrievers will be checked against unrendered template"
        )
        return [], [], False, False


def _local_query_hashes(q_path: str, q_name: str,
                        domain_vts: list, domain_edges: list,
                        chunk_context: bool = False):
    """Return the normalized hashes an up-to-date installed body may have.

    For templated retrievers, render the template with the graph's live
    domain VTs / edges first — otherwise the local template (no domain
    types injected) won't match the installed body (which has them
    baked in at install time). A retriever installed with or without the
    Entity layer is current: setup picks either one from
    ``retrieval_include_entity`` and the graph's state at install time.
    """
    from common.db.migrate import _gsql_hash, _read_local_query
    from common.db.retriever_render import TEMPLATED_RETRIEVERS, render_retriever_body

    body = _read_local_query(q_path)
    if body is None:
        return None
    if q_name not in TEMPLATED_RETRIEVERS:
        return {_gsql_hash(body)}
    return {
        _gsql_hash(render_retriever_body(
            body,
            domain_vts=domain_vts,
            domain_edges=domain_edges,
            include_entity=include_entity,
            chunk_context=chunk_context,
        ))
        for include_entity in (True, False)
    }


# The queries the migration assistant checks for a GraphRAG graph come from the
# shared canonical list (common.db.query_sets) so they can't drift from what the
# ECC rebuild and SupportAI init actually install. The opt-in ECC-checker
# queries are intentionally excluded — the checker is off by default, so those
# queries aren't part of what a graph normally needs. Loading-job and
# schema-change .gsql files aren't queries and are tracked separately by
# ``common.db.migrate.check_and_apply_schema``.
from common.db.query_sets import MIGRATION_QUERIES, with_gsql
from common.db.query_errors import (
    concise_gsql_error,
    create_response_error,
    http_error_response_body,
)
from common.db.schema_utils import gsql_output_error
_MIGRATION_QUERY_PATHS = with_gsql(MIGRATION_QUERIES)


@router.get(route_prefix + "/{graphname}/migration/status")
def migration_status(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    """Compatibility check for an existing graph. Reports each shipped
    GSQL query as ``up_to_date``, ``outdated`` (installed but body
    drifted from local), or ``not_installed`` (query expected by the
    current release but absent on TG).

    Read-only — does NOT modify the graph. Pair with
    ``POST /migration/apply`` to actually repair.

    ``schema.compatible`` says whether the graph has the base schema the
    shipped queries are written against; query repair is offered only when
    it does (graphs created before 1.4 do not and need recreating).
    ``schema.check_failed`` means the schema could not be read.
    """
    from common.db.migrate import _gsql_hash, get_installed_query_names, get_installed_query_body

    import os.path

    cred_obj = creds[1]
    conn = get_db_connection_pwd_manual(graphname, cred_obj.username, cred_obj.password)

    schema_compatible, schema_check_failed, missing_pairs = _schema_compatibility(conn, graphname)

    # Read live domain schema once for templated-retriever rendering.
    domain_vts, domain_edges, _, chunk_context = _get_domain_schema_for_render(conn, graphname)

    outdated: list[str] = []
    up_to_date: list[str] = []
    not_installed: list[str] = []
    missing_files: list[str] = []

    # Install state (authoritative) comes from the installed-query endpoints in
    # one batched call; a query absent here needs installing. For the installed
    # ones, the body is read via the query API (getQueryContent) and compared to
    # local to detect drift.
    installed_names = get_installed_query_names(conn, graphname)
    for q_path in _MIGRATION_QUERY_PATHS:
        if not os.path.exists(q_path):
            missing_files.append(q_path)
            continue
        q_name = os.path.splitext(os.path.basename(q_path))[0]
        local_hashes = _local_query_hashes(
            q_path, q_name, domain_vts, domain_edges, chunk_context
        )
        if local_hashes is None:
            missing_files.append(q_path)
            continue
        if q_name not in installed_names:
            not_installed.append(q_name)
            continue
        try:
            installed_body = get_installed_query_body(conn, graphname, q_name)
        except Exception as e:
            logger.warning(f"migration_status: reading query {q_name} failed: {e}")
            not_installed.append(q_name)
            continue
        if not installed_body:
            # Installed endpoint but no readable body — treat as needing repair.
            not_installed.append(q_name)
            continue
        if _gsql_hash(installed_body) not in local_hashes:
            outdated.append(q_name)
        else:
            up_to_date.append(q_name)

    # Prompt-override compatibility: DETERMINISTIC, LOCAL checks only. This
    # endpoint is user-triggered and must stay fast, cheap, and side-effect
    # free, so it performs NO LLM calls. For each split-prompt override present
    # for this graph, report (a) a legacy full-prompt override that will be
    # ignored at runtime, and (b) placeholder tokens that get stripped on save.
    # The LLM-based system-rule conflict review is intentionally not run here
    # (slow, costly, quota-sensitive, nondeterministic); it runs at the explicit
    # prompt-save path, where a single edited prompt is reviewed on demand.
    # Best-effort, never fatal.
    prompt_issues: dict = {}
    try:
        from common.utils.prompt_validation import find_placeholders
        from common.llm_services.base_llm import LLM_Model

        review_svc = get_llm_service(get_chat_config(graphname))
        graph_prompt_dir = os.path.join(
            "configs", "graph_configs", graphname, "prompts"
        )
        for fname in LLM_Model._SPLIT_PROMPT_SPEC:
            p = os.path.join(graph_prompt_dir, fname)
            if not os.path.exists(p):
                continue
            try:
                raw = open(p, encoding="utf-8").read()
            except Exception:
                continue
            sys_attr, _ = LLM_Model._SPLIT_PROMPT_SPEC[fname]
            if review_svc._is_legacy_full_prompt(raw, getattr(review_svc, sys_attr)):
                prompt_issues[fname] = {"legacy_full_prompt": True}
                continue
            placeholders = find_placeholders(raw)
            if placeholders:
                prompt_issues[fname] = {"removed_placeholders": placeholders}
    except Exception as e:
        logger.warning(f"migration_status prompt check failed: {e}")

    # Data-integrity health: embedding coverage and community-summary
    # completeness. DETERMINISTIC, read-only, NO LLM calls — same contract as
    # the query/prompt checks. Reported separately from ``needs_repair`` because
    # neither is fixed by a query reinstall (they have their own regenerate
    # actions). Best-effort, never fatal.
    embeddings_by_type: dict = {}
    embeddings_total_missing = 0
    community_summaries: dict = {}
    chunk_context: dict = {}
    try:
        from common.db.health import (
            embeddable_types,
            embedding_coverage,
            community_summary_health,
            chunk_context_health,
        )

        for vt in embeddable_types(conn):
            cov = embedding_coverage(conn, vt)
            if cov is not None:
                embeddings_by_type[vt] = cov
                embeddings_total_missing += cov["missing"]
        csh = community_summary_health(conn)
        if csh is not None:
            community_summaries = csh
        cch = chunk_context_health(conn)
        if cch is not None:
            chunk_context = cch
    except Exception as e:
        logger.warning(f"migration_status health check failed: {e}")

    return {
        "graphname": graphname,
        "queries": {
            "outdated": outdated,
            "up_to_date": up_to_date,
            "not_installed": not_installed,
            "missing_files": missing_files,
        },
        "schema": {
            "compatible": schema_compatible,
            "check_failed": schema_check_failed,
            "missing_pairs": [f"{e}: {f} -> {t}" for e, f, t in missing_pairs],
        },
        "prompts": prompt_issues,
        "embeddings": {
            "by_type": embeddings_by_type,
            "total_missing": embeddings_total_missing,
        },
        "embeddings_incomplete": embeddings_total_missing > 0,
        "community_summaries": community_summaries,
        "community_summaries_incomplete": bool(
            community_summaries.get("needs_resummarize", 0)
        ),
        "document_versions_missing": _document_versions_missing(conn),
        "chunk_context": chunk_context,
        "chunk_context_missing": bool(chunk_context) and not chunk_context.get("schema_ready"),
        "needs_repair": bool(outdated) or bool(not_installed) or bool(prompt_issues) or bool(missing_pairs),
        "repairable": schema_compatible,
    }


def _schema_compatibility(conn, graphname) -> tuple[bool, bool, list]:
    """``(compatible, check_failed, missing_pairs)`` for the graph's schema.
    ``missing_pairs`` lists the structural (edge, from, to) pairs that Repair
    adds. Differences are logged, not returned, since they are only useful to
    an administrator reading the logs."""
    from common.db.migrate import check_schema_compatibility

    try:
        result = check_schema_compatibility(conn)
    except Exception as e:
        logger.warning(f"migration: schema check for {graphname} failed: {e}")
        return False, True, []
    if not result.compatible:
        logger.warning(
            f"migration: graph {graphname} does not match the current base schema "
            f"and cannot be repaired in place: {'; '.join(result.differences)}"
        )
    if result.missing_pairs:
        logger.warning(
            f"migration: graph {graphname} lacks edge pairs: "
            + ", ".join(f"{e} {f}->{t}" for e, f, t in result.missing_pairs)
        )
    return result.compatible, False, result.missing_pairs


async def _proxy_regen(graphname, creds, action):
    """Forward a targeted regenerate action to ECC (synchronous) and return its
    counts. Refuses while a rebuild is in flight (both write embeddings)."""
    if get_rebuilding_graph() == graphname:
        raise HTTPException(
            status_code=409,
            detail=f"Graph '{graphname}' is being rebuilt; retry after it completes.",
        )
    auth_header = _ecc_auth_header(creds[1])
    ecc_base = graphrag_config.get("ecc", "http://graphrag-ecc:8001")
    url = f"{ecc_base}/{graphname}/graphrag/{action}"
    async with httpx.AsyncClient(timeout=None) as client:
        resp = await client.get(url, headers={"Authorization": auth_header})
    if resp.status_code != 200:
        raise HTTPException(status_code=resp.status_code, detail=resp.text[:300])
    return resp.json()


@router.post(route_prefix + "/{graphname}/migration/regenerate_embeddings")
async def migration_regenerate_embeddings(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    """Re-embed vertices missing an embedding (GML-2175). Targeted — not a full
    rebuild. Returns {regenerated, skipped}."""
    return await _proxy_regen(graphname, creds, "regenerate_embeddings")


@router.post(route_prefix + "/{graphname}/migration/regenerate_summaries")
async def migration_regenerate_summaries(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    """Re-summarize communities with placeholder/empty summaries and re-embed
    (GML-2176). Targeted — not a full rebuild. Returns {resummarized, skipped}."""
    return await _proxy_regen(graphname, creds, "regenerate_summaries")


_SCHEMA_CHANGE_WAIT_SECONDS = 1800


def _graph_has_chunk_context(conn) -> bool:
    from common.utils.chunk_context import schema_has_chunk_context
    return schema_has_chunk_context(conn.getSchema(force=True))


def _add_chunk_context_schema(graphname, creds) -> dict:
    """Add the heading_path and summary attributes to DocumentChunk, then
    install again the queries that the schema change uninstalled. The
    templated retrievers are installed in the form that shows the heading
    path. Returns the reinstall result; empty when the graph had the
    attributes."""
    from common.db.migrate import get_installed_query_names
    from common.db.retriever_render import TEMPLATED_RETRIEVERS
    from common.utils.chunk_context import SCHEMA_JOB, schema_change_gsql

    if get_rebuilding_graph() == graphname:
        raise HTTPException(
            status_code=409,
            detail=f"Graph '{graphname}' is being rebuilt; retry after it completes.",
        )
    conn = get_db_connection_pwd_manual(graphname, creds[1].username, creds[1].password)
    if _graph_has_chunk_context(conn):
        return {}
    compatible, check_failed, missing_pairs = _schema_compatibility(conn, graphname)
    if check_failed:
        raise HTTPException(status_code=503, detail="The graph's schema could not be checked. Try again shortly.")
    if not compatible:
        raise HTTPException(status_code=409, detail=_INCOMPATIBLE_SCHEMA_MESSAGE)
    if missing_pairs:
        raise HTTPException(status_code=409, detail=_MISSING_PAIRS_MESSAGE)
    if not acquire_graph_lock(graphname, "migration"):
        current = get_current_operation(graphname) or "another operation"
        raise HTTPException(
            status_code=409,
            detail=f"Graph '{graphname}' is currently busy with '{current}'. "
                   f"Wait for it to finish, then try again.",
        )
    try:
        installed = get_installed_query_names(conn, graphname)
        if SCHEMA_JOB in conn.gsql(f"USE GRAPH {graphname}\nls"):
            # Left by an earlier attempt that did not finish.
            conn.gsql(f"USE GRAPH {graphname}\nDROP JOB {SCHEMA_JOB}")
        try:
            err = gsql_output_error(conn.gsql(schema_change_gsql(graphname)))
        except Exception as e:
            # TigerGraph can close a long schema-change request while the
            # change goes on; wait for the attributes below.
            logger.warning(f"chunk context schema change on {graphname}: {e}")
            err = None
        if err:
            logger.error(f"chunk context schema change failed on {graphname}: {err}")
            raise HTTPException(
                status_code=500,
                detail="Could not add the chunk attributes to the graph schema.",
            )
        deadline = time.time() + _SCHEMA_CHANGE_WAIT_SECONDS
        while not _graph_has_chunk_context(conn):
            if time.time() > deadline:
                raise HTTPException(
                    status_code=504,
                    detail="Adding the chunk attributes did not finish. Check again later.",
                )
            time.sleep(15)
        if SCHEMA_JOB in conn.gsql(f"USE GRAPH {graphname}\nls"):
            conn.gsql(f"USE GRAPH {graphname}\nDROP JOB {SCHEMA_JOB}")

        managed = {os.path.splitext(os.path.basename(p))[0] for p in _MIGRATION_QUERY_PATHS}
        now_installed = get_installed_query_names(conn, graphname)
        missing = installed - now_installed
        rerender = sorted((installed & set(TEMPLATED_RETRIEVERS) & managed) - missing)
        result = _migration_apply_inner(
            graphname, conn,
            apply_schema=False,
            queries_outdated=rerender,
            queries_not_installed=sorted(missing & managed),
        )
        others = sorted(missing - managed)
        if others:
            logger.info(f"Reinstalling {len(others)} other queries on {graphname} after the schema change")
            conn.installQueries(others)
        return result
    finally:
        release_graph_lock(graphname, "migration")


@router.post(route_prefix + "/{graphname}/migration/chunk_context")
async def migration_chunk_context(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    """Add the chunk heading_path and summary attributes (GML-2369), install
    the queries again, and move existing chunk breadcrumbs from the chunk
    text to heading_path. Returns {moved, unchanged, not_matched}."""
    reinstall = await asyncio.to_thread(_add_chunk_context_schema, graphname, creds)
    result = await _proxy_regen(graphname, creds, "move_heading_paths")
    # The chunk text changed while the chunk count did not; build the keyword
    # index again on next use.
    from supportai.keyword_index import invalidate_keyword_index
    invalidate_keyword_index(graphname)
    if reinstall.get("errors"):
        result["query_errors"] = reinstall["errors"]
    return result


@router.post(route_prefix + "/{graphname}/migration/regenerate_chunk_summaries")
async def migration_regenerate_chunk_summaries(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    """Generate summaries for chunks without one and re-embed them
    (GML-2369). Returns {summarized, skipped}."""
    return await _proxy_regen(graphname, creds, "regenerate_chunk_summaries")


def _set_graph_keyword_search(graphname: str, enabled: bool) -> None:
    """Set ``keyword_search`` in the graph's own settings, keeping its other
    overrides."""
    from common.config import _config_file_lock

    path = os.path.join("configs", "graph_configs", graphname, "server_config.json")
    with _config_file_lock:
        graph_server_config = {}
        if os.path.exists(path):
            with open(path, "r") as f:
                graph_server_config = json.load(f)
        overrides = graph_server_config.setdefault("graphrag_config", {})
        overrides["keyword_search"] = enabled
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w") as f:
            json.dump(graph_server_config, f, indent=2)
        os.replace(tmp, path)


@router.get(route_prefix + "/{graphname}/keyword_index")
def keyword_index_status_endpoint(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    """Whether keyword search is on for the graph, and its index size."""
    from supportai.keyword_index import keyword_index_status
    return keyword_index_status(graphname, load_saved=True)


@router.post(route_prefix + "/{graphname}/keyword_index")
async def keyword_index_update(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
    payload: Annotated[dict, Body()],
):
    """Turn keyword search on or off for the graph (``{"enabled": bool}``).
    Turning it on builds the index now; a later call with ``enabled: true``
    builds it again."""
    from supportai.keyword_index import (
        build_keyword_index,
        invalidate_keyword_index,
        keyword_index_status,
    )

    _require_roles(creds[1], {"superuser", "globaldesigner"})
    enabled = bool(payload.get("enabled"))
    if enabled:
        if get_rebuilding_graph() == graphname:
            raise HTTPException(
                status_code=409,
                detail=f"Graph '{graphname}' is being rebuilt; retry after it completes.",
            )
        conn = get_db_connection_pwd_manual(graphname, creds[1].username, creds[1].password)
        await asyncio.to_thread(build_keyword_index, conn)
    else:
        invalidate_keyword_index(graphname)
    _set_graph_keyword_search(graphname, enabled)
    return keyword_index_status(graphname)


def _add_edge_pairs(conn, graphname: str, pairs: list) -> list[str]:
    """Add the structural edge ``pairs`` in one schema change job, wait until
    the graph has them, and install again the queries outside the shipped
    set that the schema change uninstalled. Returns those query names; the
    caller repairs the shipped queries. Runs under the graph lock."""
    from common.db.migrate import (
        EDGE_PAIRS_JOB, add_edge_pairs_gsql, check_schema_compatibility, get_installed_query_names,
    )

    started = time.time()
    installed = get_installed_query_names(conn, graphname)
    if EDGE_PAIRS_JOB in conn.gsql(f"USE GRAPH {graphname}\nls"):
        # Left by an earlier attempt that did not finish.
        conn.gsql(f"USE GRAPH {graphname}\nDROP JOB {EDGE_PAIRS_JOB}")
    logger.info(f"migration: adding {len(pairs)} edge pair(s) to {graphname} (job {EDGE_PAIRS_JOB})")
    try:
        err = gsql_output_error(conn.gsql(add_edge_pairs_gsql(graphname, pairs)))
    except Exception as e:
        # TigerGraph can close a long schema-change request while the change
        # goes on; wait for the pairs below.
        logger.warning(f"edge pair schema change on {graphname}: {e}")
        err = None
    if err:
        logger.error(f"edge pair schema change failed on {graphname}: {err}")
        raise HTTPException(status_code=500, detail="Could not add the missing edge pairs to the graph schema.")
    deadline = time.time() + _SCHEMA_CHANGE_WAIT_SECONDS
    while check_schema_compatibility(conn).missing_pairs:
        if time.time() > deadline:
            raise HTTPException(status_code=504, detail="Adding the edge pairs did not finish. Check again later.")
        time.sleep(15)
    if EDGE_PAIRS_JOB in conn.gsql(f"USE GRAPH {graphname}\nls"):
        conn.gsql(f"USE GRAPH {graphname}\nDROP JOB {EDGE_PAIRS_JOB}")
    logger.info(f"migration: edge pairs added to {graphname} in {time.time() - started:.0f}s")

    managed = {os.path.splitext(os.path.basename(p))[0] for p in _MIGRATION_QUERY_PATHS}
    others = sorted((installed - get_installed_query_names(conn, graphname)) - managed)
    if others:
        logger.info(f"Reinstalling {len(others)} other queries on {graphname} after the schema change")
        conn.installQueries(others)
    return others


@router.post(route_prefix + "/{graphname}/migration/apply")
def migration_apply(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
    payload: Annotated[dict | None, Body()] = None,
):
    """Apply repairs reported by ``GET /migration/status``.

    Request body (all optional):

        {
          "outdated": ["Q1", ...],      # queries whose installed body drifted from local
          "not_installed": ["Q2", ...], # required queries missing / not installed
          "apply_schema": false         # stubbed — no-op until check_and_apply_schema is implemented
        }

    The goal is that every required query ends up installed and current, so
    each listed query is (re)created and (re)installed — there is no
    per-category opt-in. When neither list is provided the endpoint detects
    the repair set itself. Only shipped query names are honored.

    Refuses with 409 a graph whose schema lacks the shipped base schema
    (created before 1.4), and with 503 when the schema cannot be read, so
    queries are never replaced with ones the graph cannot run.

    Acquires the per-graph lock for the duration of the repair so that
    a concurrent ingest / rebuild / schema-extraction on the same graph
    cannot race against the CREATE OR REPLACE + INSTALL QUERY
    sequence. Also rejects upfront if any rebuild is in flight
    (rebuilds hold their own catalog locks on TG and would deadlock).
    """
    from common.db.migrate import _gsql_hash, _extract_query_body, _read_local_query, check_and_apply_schema

    import os.path

    body = payload or {}
    # Explicit repair lists from the status check. The repair button is only
    # enabled after detection produced them, so when present apply trusts them
    # and skips its own per-query re-detection. The goal is simply that every
    # required query ends up installed and current, so every listed query is
    # (re)created and (re)installed — no per-category opt-in.
    queries_outdated = body.get("outdated")
    queries_not_installed = body.get("not_installed")
    apply_schema = bool(body.get("apply_schema", False))

    # Pre-flight: reject if any rebuild is in flight. The rebuild's
    # INSTALL QUERY ALL holds TG catalog locks that would cause our
    # CREATE OR REPLACE calls to time-out, leaving the graph half-
    # migrated.
    currently_rebuilding = get_rebuilding_graph()
    if currently_rebuilding:
        raise HTTPException(
            status_code=409,
            detail=f"Graph '{currently_rebuilding}' is currently being rebuilt. "
                   f"Migration repair cannot run while a rebuild is in flight."
        )

    # Acquire the per-graph lock so concurrent create_ingest / ingest /
    # schema_extraction can't race against our query reinstalls. They
    # all use the same lock and will 409 until we release.
    if not acquire_graph_lock(graphname, "migration"):
        current = get_current_operation(graphname) or "another operation"
        raise HTTPException(
            status_code=409,
            detail=f"Graph '{graphname}' is currently busy with '{current}'. "
                   f"Wait for it to finish before running migration repair."
        )

    try:
        cred_obj = creds[1]
        conn = get_db_connection_pwd_manual(graphname, cred_obj.username, cred_obj.password)
        compatible, check_failed, missing_pairs = _schema_compatibility(conn, graphname)
        if check_failed:
            raise HTTPException(
                status_code=503,
                detail="The graph's schema could not be checked. Try again shortly.",
            )
        if not compatible:
            raise HTTPException(status_code=409, detail=_INCOMPATIBLE_SCHEMA_MESSAGE)
        others_reinstalled: list[str] = []
        if missing_pairs:
            others_reinstalled = _add_edge_pairs(conn, graphname, missing_pairs)
            # The schema change uninstalled queries and changes how the
            # templated retrievers render, so the lists from the status check
            # are out of date: detect the repair set again.
            queries_outdated = queries_not_installed = None
        result = _migration_apply_inner(
            graphname, conn,
            queries_outdated=queries_outdated,
            queries_not_installed=queries_not_installed,
            apply_schema=apply_schema,
        )
        if missing_pairs:
            result["edge_pairs_added"] = [f"{e}: {f} -> {t}" for e, f, t in missing_pairs]
        if others_reinstalled:
            result["queries_reinstalled"] = list(result.get("queries_reinstalled") or []) + others_reinstalled
        return result
    finally:
        release_graph_lock(graphname, "migration")


_MISSING_PAIRS_MESSAGE = (
    "The graph's schema is missing connections between some vertex types. "
    "Run Repair in the Migration Assistant first, then try again."
)

_INCOMPATIBLE_SCHEMA_MESSAGE = (
    "This graph was created with an older version of GraphRAG and can't be "
    "repaired in place. Create a new graph and ingest its documents again."
)


def _document_versions_missing(conn) -> bool:
    """True when the graph's Document type lacks the checksum and outdated
    attributes or the SUPERSEDED_BY edge type. False when it cannot be read."""
    try:
        return not supportai.graph_has_document_versions(conn)
    except Exception as e:
        logger.warning(f"document version schema check failed: {e}")
        return False


_DOCUMENT_SCHEMA_WAIT_SECONDS = 1800


def _add_document_versions_schema(graphname: str, creds) -> dict:
    """Add the Document checksum and outdated attributes and the
    SUPERSEDED_BY edge type, install again the queries the schema change
    uninstalled, and create the loading jobs again in the form that loads
    the checksum. Returns the query reinstall result; empty when the graph
    already had the schema."""
    from common.db.migrate import get_installed_query_names
    from common.db.schema_utils import gsql_output_error

    if get_rebuilding_graph() == graphname:
        raise HTTPException(
            status_code=409,
            detail=f"Graph '{graphname}' is being rebuilt; retry after it completes.",
        )
    conn = get_db_connection_pwd_manual(graphname, creds[1].username, creds[1].password)
    if supportai.graph_has_document_versions(conn):
        return {}
    compatible, check_failed, missing_pairs = _schema_compatibility(conn, graphname)
    if check_failed:
        raise HTTPException(status_code=503, detail="The graph's schema could not be checked. Try again shortly.")
    if not compatible:
        raise HTTPException(status_code=409, detail=_INCOMPATIBLE_SCHEMA_MESSAGE)
    if missing_pairs:
        raise HTTPException(status_code=409, detail=_MISSING_PAIRS_MESSAGE)
    if not acquire_graph_lock(graphname, "migration"):
        current = get_current_operation(graphname) or "another operation"
        raise HTTPException(
            status_code=409,
            detail=f"Graph '{graphname}' is currently busy with '{current}'. "
                   f"Wait for it to finish, then try again.",
        )
    try:
        job = supportai.DOCUMENT_VERSIONS_SCHEMA_JOB
        installed = get_installed_query_names(conn, graphname)
        if job in conn.gsql(f"USE GRAPH {graphname}\nls"):
            # A job left by an earlier attempt that did not finish.
            conn.gsql(f"USE GRAPH {graphname}\nDROP JOB {job}")
        try:
            doc_attrs, has_superseded = supportai.document_schema_state(conn)
            versions_gsql = supportai.document_versions_schema_gsql(graphname, doc_attrs, has_superseded)
            err = gsql_output_error(conn.gsql(versions_gsql)) if versions_gsql else None
        except Exception as e:
            # A long schema change can outlive the request; the wait below
            # tells whether it finished.
            logger.warning(f"document version schema change on {graphname}: {e}")
            err = None
        if err:
            logger.error(f"document version schema change failed on {graphname}: {err}")
            raise HTTPException(
                status_code=500,
                detail="Could not add the document version attributes to the graph schema.",
            )
        deadline = time.time() + _DOCUMENT_SCHEMA_WAIT_SECONDS
        while not supportai.graph_has_document_versions(conn):
            if time.time() > deadline:
                raise HTTPException(
                    status_code=504,
                    detail="Adding the document version attributes did not finish. Check again later.",
                )
            time.sleep(15)
        if job in conn.gsql(f"USE GRAPH {graphname}\nls"):
            conn.gsql(f"USE GRAPH {graphname}\nDROP JOB {job}")

        for load_job_id in supportai._LOADING_JOB_GSQL_FILES:
            supportai._ensure_loading_jobs(conn, graphname, load_job_id)

        managed = {os.path.splitext(os.path.basename(p))[0] for p in _MIGRATION_QUERY_PATHS}
        missing = installed - get_installed_query_names(conn, graphname)
        result = _migration_apply_inner(
            graphname, conn,
            apply_schema=False,
            queries_outdated=[],
            queries_not_installed=sorted(missing & managed),
        )
        others = sorted(missing - managed)
        if others:
            logger.info(f"Reinstalling {len(others)} other queries on {graphname} after the schema change")
            conn.installQueries(others)
        return result
    finally:
        release_graph_lock(graphname, "migration")


@router.post(route_prefix + "/{graphname}/migration/document_versions")
async def migration_document_versions(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    """Add the Document checksum and outdated attributes and the
    SUPERSEDED_BY edge type to an existing graph, then install
    again the queries and loading jobs. Returns the query reinstall result."""
    await asyncio.to_thread(_require_document_admin, creds[1], graphname)
    result = await asyncio.to_thread(_add_document_versions_schema, graphname, creds)
    return {"graphname": graphname, "updated": True, "query_errors": result.get("errors", [])}


def _migration_apply_inner(
    graphname: str,
    conn,
    apply_schema: bool,
    queries_outdated: list[str] | None = None,
    queries_not_installed: list[str] | None = None,
):
    """Body of migration_apply, separated so the outer wrapper handles
    the graph-lock acquire/release boilerplate.
    """
    from common.db.migrate import _gsql_hash, get_installed_query_names, get_installed_query_body, check_and_apply_schema
    from common.db.query_install import install_query_set
    import os.path

    # Read live domain schema for templated-retriever rendering.
    domain_vts, domain_edges, include_entity, chunk_context = _get_domain_schema_for_render(conn, graphname)

    reinstalled: list[str] = []
    installed_new: list[str] = []
    errors: list[dict] = []

    # Shipped query name -> local .gsql path.
    name_to_path = {
        os.path.splitext(os.path.basename(p))[0]: p
        for p in _MIGRATION_QUERY_PATHS if os.path.exists(p)
    }

    paths_to_create: list[tuple[str, bool]] = []  # (path, was_installed)

    if queries_outdated is not None or queries_not_installed is not None:
        # The status check already detected what needs repair and enabled the
        # repair button with these lists — trust them and skip the redundant
        # re-detection. Every listed query is (re)created and (re)installed;
        # only shipped query names are honored.
        for name in (queries_outdated or []):
            p = name_to_path.get(name)
            if p:
                paths_to_create.append((p, True))
            else:
                errors.append({"query": name, "phase": "detect", "error": "unknown query"})
        for name in (queries_not_installed or []):
            p = name_to_path.get(name)
            if p:
                paths_to_create.append((p, False))
            else:
                errors.append({"query": name, "phase": "detect", "error": "unknown query"})
    else:
        # No explicit lists: detect what needs repair ourselves. A required
        # query needs (re)create + (re)install if it isn't installed (absent
        # from the installed-query endpoints — covers "never created" too) or
        # its installed body differs from local (after rendering templated
        # retrievers). Install state comes from one batched call.
        installed_names = get_installed_query_names(conn, graphname)
        for q_path in _MIGRATION_QUERY_PATHS:
            if not os.path.exists(q_path):
                continue
            q_name = os.path.splitext(os.path.basename(q_path))[0]
            local_hashes = _local_query_hashes(
                q_path, q_name, domain_vts, domain_edges, chunk_context
            )
            if local_hashes is None:
                continue
            if q_name not in installed_names:
                paths_to_create.append((q_path, False))
                continue
            try:
                installed_body = get_installed_query_body(conn, graphname, q_name)
            except Exception as e:
                errors.append({"query": q_name, "phase": "detect", "error": str(e)})
                continue
            if not installed_body or _gsql_hash(installed_body) not in local_hashes:
                paths_to_create.append((q_path, True))

    # Pass 1: re-create each drifted/missing query body (CREATE OR REPLACE).
    # Templated retrievers get rendered with the live domain schema before
    # being sent — same as install_retrievers does at init time. Otherwise
    # we'd push the un-templated body and the next rebuild's hybrid/
    # community walks wouldn't traverse domain edges.
    from common.db.retriever_render import TEMPLATED_RETRIEVERS, render_retriever_body
    for q_path, was_installed in paths_to_create:
        q_name = os.path.splitext(os.path.basename(q_path))[0]
        try:
            with open(q_path, "r") as f:
                q_body = f.read()
            if q_name in TEMPLATED_RETRIEVERS:
                q_body = render_retriever_body(
                    q_body,
                    domain_vts=domain_vts,
                    domain_edges=domain_edges,
                    include_entity=include_entity,
                    chunk_context=chunk_context,
                )
            # Create/replace the body via the pyTigerGraph query API
            # (createQuery -> POST /gsql/v1/queries). Distinguish a TigerGraph
            # query error — the body fails type/semantic checks, so TG saves it
            # as a draft and returns an explanatory ``message`` — from a genuine
            # HTTP/transport error. A query error is definitive: report the
            # response ``message`` directly, with no retry. Only a transport
            # error (no TG query-error body) falls back to a GSQL CREATE, whose
            # error text (returned as a string, not raised) is checked and
            # compressed for display.
            conn.graphname = graphname
            tg_err = None
            try:
                res = conn.createQuery(q_body)
                tg_err = create_response_error(res)
            except Exception as create_exc:
                tg_err = create_response_error(http_error_response_body(create_exc))
                if not tg_err:
                    logger.info(f"Migration: createQuery transport error for '{q_name}'; gsql fallback: {create_exc}")
                    gres = conn.gsql(f"USE GRAPH {graphname}\nBEGIN\n{q_body}\nEND\n")
                    if gsql_output_error(gres):
                        logger.debug(f"Migration: full gsql result for '{q_name}': {gres}")
                        tg_err = concise_gsql_error(gres)
            if tg_err:
                raise Exception(tg_err)
            logger.info(f"Migration: created/updated '{q_name}'")
            if was_installed:
                reinstalled.append(q_name)
            else:
                installed_new.append(q_name)
        except Exception as e:
            # ``e`` already carries a display-ready message (the TG response
            # ``message`` for a query error, or a compressed gsql error);
            # other failures (file read / render) surface their own text.
            logger.error(f"Migration: failed to create '{q_name}': {e}", exc_info=True)
            errors.append({"query": q_name, "phase": "create", "error": str(e)[:400]})

    # Pass 2: install ONLY the queries just re-created, by name — never
    # INSTALL QUERY ALL, which recompiles every query on the graph and is the
    # dominant cost of a repair. Uses the shared async-submit + poll utility
    # (common.db.query_install) rather than pyTigerGraph's installQueries.
    to_install = reinstalled + installed_new
    if to_install:
        try:
            install_query_set(conn, to_install)
            logger.info(f"Migration: installed {len(to_install)} query(ies): {', '.join(to_install)}")
        except Exception as e:
            logger.error(f"Migration: installing {to_install} failed: {e}", exc_info=True)
            errors.append({"query": ", ".join(to_install), "phase": "install", "error": concise_gsql_error(e)})

    schema_result = {"applied": [], "skipped_reason": "skipped by request"}
    if apply_schema:
        try:
            schema_result = check_and_apply_schema(conn, graphname)
        except Exception as e:
            logger.error(f"Migration: schema repair failed: {e}", exc_info=True)
            errors.append({"query": "*", "phase": "schema", "error": str(e)})

    return {
        "graphname": graphname,
        "queries_reinstalled": reinstalled,
        "queries_installed_new": installed_new,
        "schema_result": schema_result,
        "errors": errors,
        "success": not errors,
    }


_CREATE_QUERY_NAME_RE = re.compile(
    r"(?is)^\s*CREATE\s+(?:OR\s+REPLACE\s+)?QUERY\s+([A-Za-z_][A-Za-z0-9_]*)"
)


def _user_query_gsql(header: str, gsql: str, graphname: str) -> str:
    """Normalize pasted GSQL into a CREATE OR REPLACE QUERY statement."""
    text = re.sub(r"(?im)^\s*USE\s+GRAPH\s+\S+\s*;?\s*", "", (gsql or "").strip()).strip()
    if not text:
        raise HTTPException(status_code=400, detail=f"GSQL is empty for query '{header}'.")
    m = _CREATE_QUERY_NAME_RE.match(text)
    if m:
        qname = m.group(1)
        if qname != header:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"GSQL query name '{qname}' does not match the name field "
                    f"'{header}'."
                ),
            )
        if not re.match(r"(?is)^\s*CREATE\s+OR\s+REPLACE\s+QUERY\b", text):
            text = re.sub(
                r"(?is)^\s*CREATE\s+QUERY\b",
                "CREATE OR REPLACE QUERY",
                text,
                count=1,
            )
        return text
    return (
        f"CREATE OR REPLACE QUERY {header}() FOR GRAPH {graphname} {{\n{text}\n}}\n"
    )


def _create_user_query(conn, graphname: str, header: str, query_body: str) -> None:
    """CREATE OR REPLACE via createQuery REST, with GSQL fallback."""
    conn.graphname = graphname
    tg_err = None
    try:
        res = conn.createQuery(query_body)
        tg_err = create_response_error(res)
    except Exception as create_exc:
        tg_err = create_response_error(http_error_response_body(create_exc))
        if not tg_err:
            logger.info(
                "Register: createQuery transport error for '%s'; gsql fallback: %s",
                header,
                create_exc,
            )
            gres = conn.gsql(f"USE GRAPH {graphname}\nBEGIN\n{query_body}\nEND\n")
            if gsql_output_error(gres):
                logger.debug("Register: full gsql result for '%s': %s", header, gres)
                tg_err = concise_gsql_error(gres)
    if tg_err:
        raise HTTPException(
            status_code=400,
            detail=f"Failed to create query '{header}': {tg_err}",
        )


def _require_query_tool_admin(credentials, graphname: str) -> None:
    _require_document_admin(credentials, graphname, "manage its query tools")


def _query_tool_conn(creds, graphname: str):
    cred_obj = creds[1]
    conn = get_db_connection_pwd_manual(graphname, cred_obj.username, cred_obj.password)
    conn.graphname = graphname
    return conn


def _query_name_or_400(name, new_tool: bool = True) -> str:
    from tools.gsql_query_tools import MAX_QUERY_NAME, graphrag_query_names, valid_query_name

    name = str(name or "").strip()
    if not valid_query_name(name):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid query name '{name}'. Use letters, digits and underscores; "
            "start with a letter or underscore.",
        )
    if not new_tool:
        return name
    if len(name) > MAX_QUERY_NAME:
        raise HTTPException(
            status_code=400,
            detail=f"Query name '{name}' is too long. Use at most {MAX_QUERY_NAME} characters.",
        )
    if name in graphrag_query_names():
        raise HTTPException(
            status_code=400,
            detail=f"'{name}' is a query that GraphRAG installs itself; it cannot be a tool.",
        )
    return name


# Queries installing in the background from the Query Tools card:
# (graph, query) -> state. TigerGraph also reports a query that is installing,
# so the state survives a restart of this service; this record adds the
# outcome of a failed install.
_query_installs: dict[tuple[str, str], dict] = {}
_query_installs_lock = threading.Lock()


# How long a save waits for a new query to be created before it answers
# ``status: creating``. TigerGraph creates a query only after any install in
# progress ends, also one on another graph, which can take minutes.
CREATE_WAIT_SECONDS = 20


def _start_install(conn, graphname: str, name: str, status: str = "installing") -> None:
    """Mark the query as creating or installing, or raise 409 when it already is."""
    key = (graphname, name)
    with _query_installs_lock:
        current = _query_installs.get(key, {}).get("status")
        if current == "installing":
            raise HTTPException(status_code=409, detail=f"Query '{name}' is already being installed.")
        if current == "creating":
            raise HTTPException(status_code=409, detail=f"Query '{name}' is already being created.")
        _query_installs[key] = {"status": status, "error": None, "started": time.time()}


def _install_in_background(conn, graphname: str, name: str) -> None:
    # Installing can take minutes, longer than a request may wait.
    threading.Thread(
        target=_install_query, args=(conn, graphname, name),
        name=f"install-{graphname}-{name}", daemon=True,
    ).start()


def _create_query(conn, graphname: str, name: str, gsql_text: str, fields: dict,
                  param_descriptions: dict, install: bool,
                  created: threading.Event | None = None) -> None:
    """Create a new query with its description, then install it when asked;
    record the outcome. Runs in a thread, so a save does not wait for
    another install to end. ``created`` is set once the query and its
    description are saved, or the attempt failed."""
    try:
        _create_and_describe(conn, graphname, name, gsql_text, fields, param_descriptions, install)
    finally:
        if created is not None:
            created.set()
    with _query_installs_lock:
        installing = _query_installs.get((graphname, name), {}).get("status") == "installing"
    if installing:
        _install_query(conn, graphname, name)


def _create_and_describe(conn, graphname: str, name: str, gsql_text: str, fields: dict,
                         param_descriptions: dict, install: bool) -> None:
    from tools import gsql_query_tools as qt

    key = (graphname, name)
    try:
        _create_user_query(conn, graphname, name, gsql_text)
    except Exception as exc:
        error = exc.detail if isinstance(exc, HTTPException) else f"Failed to create query '{name}': {exc}"
        with _query_installs_lock:
            _query_installs[key] = {"status": "create_failed", "error": error, "finished": time.time()}
        return
    try:
        # TigerGraph keeps a created query's descriptions through its
        # install, so the description is saved before the install starts
        # and survives a restart of this service during the install.
        qt.write_description(conn, graphname, name, fields, param_descriptions)
    except Exception as exc:
        error = str(exc) if isinstance(exc, ValueError) else (
            f"Created the query, but its description was not saved: {exc}")
        with _query_installs_lock:
            _query_installs[key] = {"status": "create_failed", "error": error, "finished": time.time()}
        return
    with _query_installs_lock:
        if not install:
            _query_installs.pop(key, None)
            return
        _query_installs[key] = {**_query_installs.get(key, {}), "status": "installing"}


def _install_query(conn, graphname: str, name: str) -> None:
    """Install a query whose description is already saved; record the
    outcome."""
    from common.db.query_install import install_query_set

    try:
        install_query_set(conn, [name])
        state = {"status": "done", "error": None}
    except Exception as exc:
        logger.error("Query description: install failed for %s: %s", name, exc, exc_info=True)
        state = {"status": "failed", "error": f"The query was not installed: {concise_gsql_error(exc)}"}
    with _query_installs_lock:
        key = (graphname, name)
        _query_installs[key] = {**_query_installs.get(key, {}), **state, "finished": time.time()}


@router.get(route_prefix + "/{graphname}/query_descriptions")
def ui_list_installed_queries(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    """Stage 1: the names of the graph's queries, installed or not, to pick
    one to describe."""
    from tools.gsql_query_tools import query_states, user_query_names

    _require_query_tool_admin(creds[1], graphname)
    try:
        states = query_states(_query_tool_conn(creds, graphname), graphname)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Could not list queries: {exc}") from exc
    return {"queries": user_query_names(states)}


@router.get(route_prefix + "/{graphname}/query_descriptions/{query_name}")
def ui_get_query_description(
    graphname: ValidGraphName,
    query_name: str,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    """Stage 1: a query's tool block, the other description text, and its
    parameters with their types, descriptions and defaults."""
    from tools import gsql_query_tools as qt

    _require_query_tool_admin(creds[1], graphname)
    name = _query_name_or_400(query_name)
    conn = _query_tool_conn(creds, graphname)
    try:
        row = qt.read_descriptions(conn, graphname, [name]).get(name)
        typed = qt.read_param_types(conn, name) if row is not None else []
    except Exception as exc:
        # TigerGraph raises "does not exist" for an unknown query name.
        if "does not exist" in str(exc).lower():
            row = None
        else:
            raise HTTPException(status_code=400, detail=f"Could not read query '{name}': {exc}") from exc
    if row is None:
        raise HTTPException(status_code=404, detail=f"Query '{name}' is not on graph '{graphname}'.")
    fields, other, problem = qt.parse_tool_block(row.get("description"))
    return {
        "name": name,
        "install": _install_state(conn, graphname, name),
        "fields": fields,
        "problem": problem if qt.BLOCK_START in (row.get("description") or "") else None,
        "other_text": other,
        "params": qt.build_params(row.get("parameters"), typed),
    }


@router.post(route_prefix + "/{graphname}/query_descriptions")
def ui_save_query_description(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
    payload: Annotated[dict | None, Body()] = None,
):
    """Stage 1: write a query's tool block and parameter descriptions. With
    ``gsql``, create the query first; with ``install`` also, install it in the
    background (``status: installing``; see the install route). A create that
    is still waiting after ``CREATE_WAIT_SECONDS`` goes on in the background
    (``status: creating``). Does not register a tool."""
    from tools import gsql_query_tools as qt

    _require_query_tool_admin(creds[1], graphname)
    body = payload or {}
    name = _query_name_or_400(body.get("name"))
    fields = {key: str(body.get(key) or "").strip() for key, _ in qt.FIELDS}
    for key, label in qt.FIELDS:
        if key in qt.REQUIRED_FIELDS and not fields[key]:
            raise HTTPException(status_code=400, detail=f'"{label}" is required.')
    param_descriptions = body.get("param_descriptions") or {}
    if not isinstance(param_descriptions, dict):
        raise HTTPException(status_code=400, detail="param_descriptions must be an object.")
    gsql = str(body.get("gsql") or "").strip()
    install = bool(body.get("install"))
    conn = _query_tool_conn(creds, graphname)
    created = qt.query_states(conn, graphname)
    if gsql and name in created:
        raise HTTPException(
            status_code=400,
            detail=f"Query '{name}' already exists on graph '{graphname}'. GSQL is only for "
            "a new query; change an existing query in TigerGraph.",
        )
    if gsql:
        key = (graphname, name)
        gsql_text = _user_query_gsql(name, gsql, graphname)
        # Marked before the query is created, so a second save of the same
        # new query is refused.
        _start_install(conn, graphname, name, status="creating")
        created = threading.Event()
        threading.Thread(
            target=_create_query,
            args=(conn, graphname, name, gsql_text, fields, param_descriptions, install, created),
            name=f"create-{graphname}-{name}", daemon=True,
        ).start()
        created.wait(CREATE_WAIT_SECONDS)
        with _query_installs_lock:
            record = dict(_query_installs.get(key) or {})
            if record.get("status") == "create_failed":
                _query_installs.pop(key, None)
        status = record.get("status")
        if status == "create_failed":
            raise HTTPException(status_code=400, detail=record.get("error"))
        if status == "creating":
            return {"name": name, "created": False, "status": "creating", "registered": False}
        if install:
            return {"name": name, "created": True, "status": "installing", "registered": False}
        return {"name": name, "created": True, "status": "not_installed", "registered": False}
    if name not in created:
        raise HTTPException(
            status_code=400,
            detail=f"Query '{name}' does not exist on graph '{graphname}'. "
            "Paste its GSQL to create it.",
        )
    try:
        qt.write_description(conn, graphname, name, fields, param_descriptions)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"name": name, "created": False, "status": "done",
            "registered": name in qt.load_registered(graphname)}


def _install_state(conn, graphname: str, name: str) -> dict:
    """``{"status", "error"}``: ``creating`` (a save is waiting for
    TigerGraph to create it), ``create_failed`` (that save failed; reported
    once), ``done`` (installed), ``installing``, ``failed`` (the last install
    from this card failed), ``not_installed``, or ``missing`` (no such
    query)."""
    from tools.gsql_query_tools import query_states

    state = query_states(conn, graphname).get(name)
    with _query_installs_lock:
        record = dict(_query_installs.get((graphname, name)) or {})
        if record.get("status") == "create_failed":
            # Reported once; a later save starts again.
            _query_installs.pop((graphname, name), None)
    if record.get("status") == "creating":
        return {"status": "creating", "error": None}
    if record.get("status") == "create_failed":
        return {"status": "create_failed", "error": record.get("error")}
    if state is None:
        return {"status": "missing", "error": None}
    if state["installed"]:
        return {"status": "done", "error": None}
    if state["installing"] or record.get("status") == "installing":
        return {"status": "installing", "error": None}
    if record.get("status") == "failed":
        return {"status": "failed", "error": record.get("error")}
    return {"status": "not_installed", "error": None}


@router.get(route_prefix + "/{graphname}/query_descriptions/{query_name}/install")
def ui_query_install_status(
    graphname: ValidGraphName,
    query_name: str,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    """Stage 1: a query's install state (see ``_install_state``)."""
    _require_query_tool_admin(creds[1], graphname)
    name = _query_name_or_400(query_name)
    return {"name": name, **_install_state(_query_tool_conn(creds, graphname), graphname, name)}


@router.post(route_prefix + "/{graphname}/query_descriptions/{query_name}/install")
def ui_install_query(
    graphname: ValidGraphName,
    query_name: str,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    """Stage 1: install a query that is created but not installed, in the
    background (``status: installing``)."""
    _require_query_tool_admin(creds[1], graphname)
    name = _query_name_or_400(query_name)
    conn = _query_tool_conn(creds, graphname)
    state = _install_state(conn, graphname, name)
    if state["status"] == "missing":
        raise HTTPException(status_code=404, detail=f"Query '{name}' is not on graph '{graphname}'.")
    if state["status"] in ("done", "installing"):
        return {"name": name, **state}
    _start_install(conn, graphname, name)
    _install_in_background(conn, graphname, name)
    return {"name": name, "status": "installing", "error": None}


@router.post(route_prefix + "/{graphname}/query_descriptions/remove")
def ui_remove_query_description(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
    payload: Annotated[dict | None, Body()] = None,
):
    """Stage 1: remove only the tool block of a query description."""
    from tools import gsql_query_tools as qt

    _require_query_tool_admin(creds[1], graphname)
    name = _query_name_or_400((payload or {}).get("name"))
    try:
        qt.remove_description_block(_query_tool_conn(creds, graphname), graphname, name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"name": name}


@router.get(route_prefix + "/{graphname}/query_tools")
def ui_list_query_tools(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    """Stage 2: the registered tools of the graph, from the stored list."""
    from tools import gsql_query_tools as qt

    tools = qt.load_registered(graphname)
    return {"tools": [tools[k] for k in sorted(tools)]}


@router.post(route_prefix + "/{graphname}/query_tools/discover")
def ui_discover_query_tools(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    """Stage 2: read the installed queries once; list those with a valid tool
    block and the others with the reason they were skipped."""
    from tools import gsql_query_tools as qt

    _require_query_tool_admin(creds[1], graphname)
    try:
        return qt.discover(_query_tool_conn(creds, graphname), graphname,
                           qt.load_registered(graphname))
    except Exception as exc:
        logger.warning("Query tool discovery failed on %s: %s", graphname, exc)
        raise HTTPException(status_code=400, detail=f"Discover failed: {exc}") from exc


def _names_from(payload, new_tools: bool = True) -> list[str]:
    names = (payload or {}).get("names") or []
    if isinstance(names, str):
        names = [names]
    names = [_query_name_or_400(n, new_tools) for n in names]
    if not names:
        raise HTTPException(status_code=400, detail="Select at least one query.")
    return names


@router.post(route_prefix + "/{graphname}/query_tools/register")
def ui_register_query_tools(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
    payload: Annotated[dict | None, Body()] = None,
):
    """Stage 2: register the selected queries as tools and save them."""
    from tools import gsql_query_tools as qt

    _require_query_tool_admin(creds[1], graphname)
    names = _names_from(payload)
    try:
        return qt.register(_query_tool_conn(creds, graphname), graphname, names, creds[1].username)
    except Exception as exc:
        logger.warning("Query tool registration failed on %s: %s", graphname, exc)
        raise HTTPException(status_code=400, detail=f"Register failed: {exc}") from exc


@router.post(route_prefix + "/{graphname}/query_tools/unregister")
def ui_unregister_query_tools(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
    payload: Annotated[dict | None, Body()] = None,
):
    """Stage 2: remove tools from the stored list. The query and its
    description in TigerGraph are not changed."""
    from tools import gsql_query_tools as qt

    _require_query_tool_admin(creds[1], graphname)
    return {"unregistered": qt.unregister(graphname, _names_from(payload, new_tools=False))}


@router.post(route_prefix + "/{graphname}/initialize_graph")
def init_graph(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
    bg_tasks: BackgroundTasks,
    payload: Annotated[dict | None, Body()] = None,
):
    """
    Submit a TigerGraph knowledge-graph initialization job.

    Returns 202 immediately with ``{"status": "submitted", "graphname": ...}``;
    the long-running work (structural schema, optional domain schema apply,
    retriever installs) runs in a BackgroundTask. UI clients poll
    ``GET /ui/{graphname}/initialize_status`` for state and final result.

    The structural GraphRAG schema (Document, DocumentChunk, Entity,
    EntityType, RelationshipType, Content, Community, Image and their
    structural edges) is always created if missing.

    Optionally accepts a JSON body:

        {"schema_gsql": "ADD VERTEX Company(...); ...",
         "use_existing_schema": true}

    When ``schema_gsql`` is provided, the pasted text is parsed
    permissively, structural-type collisions and dangling pairs are
    dropped, the diff against the current graph is computed, and the
    additive delta is applied. Existing types are never dropped.

    When ``use_existing_schema`` is true, the graph's current
    user-defined vertex/edge types are adopted as the domain schema
    (retrievers are installed against them). Mutually exclusive with
    ``schema_gsql`` — sending both is a 400.

    Pre-flight eligibility check rejects:
      * ``structural_present`` — graph already has GraphRAG structural
        types (Entity / Document / etc.). User must manually drop them
        before re-initializing.
      * ``user_types_present_strict`` — graph has user-defined types
        AND the caller asked for a new schema (``schema_gsql``). Mixing
        a fresh schema on top of pre-existing types risks corruption;
        force a manual cleanup.
      * ``user_types_present`` — graph has user-defined types and the
        caller asked for ``none`` (no domain schema). The UI re-submits
        with ``use_existing_schema=true`` if the user confirms.
    """
    schema_gsql = (
        (payload or {}).get("schema_gsql") if isinstance(payload, dict) else None
    )
    use_existing_schema = bool(
        (payload or {}).get("use_existing_schema") if isinstance(payload, dict) else False
    )
    existing_vertex_descs = (payload or {}).get("vertex_descriptions") or {}
    existing_edge_descs = (payload or {}).get("edge_descriptions") or {}
    if not isinstance(existing_vertex_descs, dict):
        existing_vertex_descs = {}
    if not isinstance(existing_edge_descs, dict):
        existing_edge_descs = {}
    if schema_gsql and use_existing_schema:
        raise HTTPException(
            status_code=400,
            detail="schema_gsql and use_existing_schema are mutually exclusive.",
        )
    cred_obj = creds[1]
    auth_header = "Basic " + base64.b64encode(
        f"{cred_obj.username}:{cred_obj.password}".encode()
    ).decode()

    # Pre-flight eligibility check: introspect the live schema and
    # decide whether to proceed, reject, or adopt existing types.
    eligibility = _check_init_eligibility(auth_header, graphname)
    if eligibility["state"] == "structural_present":
        raise HTTPException(
            status_code=409,
            detail={
                "reason": "structural_present",
                "message": "Existing GraphRAG schema detected, manual cleanup required.",
                "structural_types": eligibility["structural_types"],
            },
        )
    if eligibility["state"] == "user_types_present":
        user_types = eligibility["user_vertex_types"] + eligibility["user_edge_types"]
        if schema_gsql:
            raise HTTPException(
                status_code=409,
                detail={
                    "reason": "user_types_present_strict",
                    "message": (
                        f"Graph already has types: {', '.join(user_types)}. "
                        "Manual cleanup required before extracting or applying a new schema."
                    ),
                    "user_vertex_types": eligibility["user_vertex_types"],
                    "user_edge_types": eligibility["user_edge_types"],
                },
            )
        if not use_existing_schema:
            raise HTTPException(
                status_code=409,
                detail={
                    "reason": "user_types_present",
                    "message": (
                        f"Graph '{graphname}' already has types: "
                        f"{', '.join(user_types)}. "
                        "Use them as the domain schema, or cancel and clean manually."
                    ),
                    "user_vertex_types": eligibility["user_vertex_types"],
                    "user_edge_types": eligibility["user_edge_types"],
                },
            )
    # else: state == "empty" → proceed normally

    # Atomically check-and-reserve so two concurrent /initialize_graph
    # requests for the same graph can't both enqueue background jobs.
    reserved_collision = _try_reserve_init(graphname)
    if reserved_collision is not None:
        raise HTTPException(
            status_code=409,
            detail=f"Initialization already in progress for graph '{graphname}'",
        )

    def _run_init():
        setup_started = time.time()
        try:
            # Check a pasted schema before the graph changes, so a bad
            # schema fails the setup with the graph untouched.
            proposal = None
            if isinstance(schema_gsql, str) and schema_gsql.strip():
                proposal = schema_utils_mod.parse_gsql_schema(schema_gsql)
                problems = schema_utils_mod.check_pasted_schema(schema_gsql, proposal)
                if problems:
                    LogWriter.error(f"Pasted schema for {graphname} rejected: {'; '.join(problems)}")
                    _set_init_state(
                        graphname, state="error",
                        message="The pasted schema has errors",
                        error=" ".join(problems),
                        completed_at=time.time(),
                    )
                    return
                proposal.drop_dangling_pairs()
            # With a domain schema, the queries are created and installed
            # once, after the final schema (GraphRAG schema, domain types and
            # edge pairs) exists.
            defer_queries = proposal is not None or bool(use_existing_schema)

            _set_init_state(
                graphname, state="running",
                message="Initializing structural schema",
            )
            _, conn = ws_basic_auth(auth_header, graphname)
            LogWriter.info(f"Initializing graph: {graphname}")
            resp = supportai.init_supportai(conn, graphname, install_queries=not defer_queries)
            schema_res, index_res, query_res = resp[0], resp[1], resp[2]

            if proposal is None and use_existing_schema:
                # Build a proposal from the live user-defined types so
                # apply_proposal registers them as the domain schema. The
                # diff is a no-op because the types already exist; this run
                # only writes type metadata (descriptions).
                proposal = _build_proposal_from_live_schema(
                    conn,
                    vertex_descriptions=existing_vertex_descs,
                    edge_descriptions=existing_edge_descs,
                )
                LogWriter.info(
                    f"Adopting existing schema as domain for {graphname}: "
                    f"{len(proposal.vertices)} vertex types, "
                    f"{len(proposal.edges)} edge types"
                )

            domain_schema_status: dict | None = None
            domain_failed = False
            if proposal is not None:
                _set_init_state(graphname, message="Applying domain schema")
                LogWriter.info(
                    f"Applying domain schema proposal for graph: {graphname}"
                )
                domain_schema_status = schema_utils_mod.apply_proposal(
                    conn, graphname, proposal,
                    progress=lambda msg: _set_init_state(
                        graphname, message=msg
                    ),
                    install_retrievers=False,
                )
                LogWriter.info(
                    f"Domain schema status for {graphname}: "
                    f"{domain_schema_status['status']} "
                    f"({len(domain_schema_status['statements'])} stmts)"
                )
                domain_failed = domain_schema_status.get("status") == "error"
                if domain_failed:
                    LogWriter.error(
                        f"Domain schema apply failed for {graphname}: "
                        f"{domain_schema_status.get('error')}"
                    )

            query_errors: list = []
            if defer_queries:
                _set_init_state(graphname, message="Installing queries")
                render = {"domain_vts": [], "domain_edges": [], "include_entity": True}
                if not domain_failed:
                    render = schema_utils_mod.retriever_render_args(conn, graphname, proposal)
                # After a failed domain apply, the GraphRAG queries are still
                # installed for the GraphRAG schema, so the graph is usable.
                qres = supportai.install_graph_queries(
                    conn, graphname, render["domain_vts"], render["domain_edges"],
                    render["include_entity"],
                )
                query_errors = qres["errors"]
                query_res = (f"created {len(qres['created'])}, installed {len(qres['installed'])}"
                             + (f", errors: {query_errors}" if query_errors else ""))

            if domain_failed:
                _set_init_state(
                    graphname,
                    state="error",
                    message="Domain schema apply failed",
                    error=domain_schema_status.get("error"),
                    completed_at=time.time(),
                    result={"domain_schema_status": domain_schema_status},
                )
                return

            LogWriter.info(
                f"Graph initialization completed for: {graphname} "
                f"in {time.time() - setup_started:.1f}s"
            )

            result = {
                "status": "success",
                "message": f"Graph '{graphname}' initialized successfully",
                "graphname": graphname,
                "host_name": conn._tg_connection.host,
                "schema_creation_status": json.dumps(schema_res),
                "index_creation_status": json.dumps(index_res),
                "query_creation_status": json.dumps(query_res),
            }
            if query_errors:
                result["query_errors"] = query_errors
            if domain_schema_status is not None:
                result["domain_schema_status"] = domain_schema_status

            _set_init_state(
                graphname,
                state="completed",
                message="Initialization completed successfully",
                completed_at=time.time(),
                result=result,
            )
        except Exception as e:
            LogWriter.error(f"Error initializing graph {graphname}: {str(e)}")
            _set_init_state(
                graphname,
                state="error",
                message=f"Initialization failed: {e}",
                error=str(e),
                completed_at=time.time(),
            )

    bg_tasks.add_task(_run_init)
    return {
        "status": "submitted",
        "graphname": graphname,
        "message": "Initialization started; poll initialize_status for progress.",
    }


@router.get(route_prefix + "/{graphname}/initialize_status")
def get_initialize_status(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    """Return the current init state for *graphname*.

    States:
      * ``unknown``  — no init has ever been submitted for this graph
        (or the worker restarted, dropping in-memory state).
      * ``queued``   — submitted, background task not yet running.
      * ``running``  — backend is doing work; ``message`` describes the phase.
      * ``completed``— done; ``result`` carries the final init payload.
      * ``error``    — failed; ``error`` carries the failure reason.
    """
    return _get_init_state(graphname)


def _sweep_legacy_schema_subdirs(graphname: str) -> None:
    """Remove any ``_schema_<id>/`` staging subdirectories under the
    graph's uploads tree. Idempotent — safe to call on every
    sample-upload request.
    """
    for parent in (
        graph_docs.source_dir(graphname, graph_docs.UPLOADS),
        graph_docs.converted_dir(graphname, graph_docs.UPLOADS),
    ):
        if not os.path.isdir(parent):
            continue
        for name in os.listdir(parent):
            if name.startswith("_schema_"):
                stale = os.path.join(parent, name)
                if os.path.isdir(stale):
                    try:
                        shutil.rmtree(stale)
                    except OSError as exc:
                        logger.warning(
                            f"Could not remove legacy schema subdir {stale}: {exc}"
                        )


@router.post(route_prefix + "/{graphname}/convert_sample_files")
async def convert_sample_files(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
    files: Annotated[list[UploadFile], File(description="Sample documents (≤5)")],
    overwrite: bool = False,
    skip: str | None = None,
):
    """
    Step 1/2 of the sample-doc schema extraction flow:

    Save uploaded sample files to the graph's kept uploads folder and
    convert each to JSONL in its converted folder. Files
    are persisted so the Ingest Document dialog can reuse them, and
    the JSONL cache means a subsequent Ingest run won't re-convert.

    Returns the list of saved filenames so the caller can pass them
    to ``POST /ui/<graph>/extract_schema_from_jsonl``.

    Collision handling mirrors ``POST /uploads``:
      * ``overwrite=false`` (default) and any filename already exists →
        ``{"status": "conflict", "existing_files": [...]}`` is returned
        and nothing is written. Pre-flight via ``POST /uploads/check``
        before sending bytes to avoid re-uploading on conflict.
      * ``overwrite=true`` replaces the existing file (and its cached
        JSONL) before re-converting.
      * ``skip`` is a comma-separated list of filenames to drop from the
        incoming set silently — useful when the user chose "skip" on a
        conflict prompt for a subset of files.

    Concurrent schema-extraction requests against the same graph are
    rejected with 409 — only one runs at a time.

    No LLM call. Caps come from ``graphrag_config``:
      * ``schema_max_sample_files`` (default 5) — file count
      * ``schema_max_total_mb`` (default 50) — cumulative upload size

    Per-file size is bounded only by the cumulative cap, so a single
    file may use the full budget.
    """
    # The samples are kept as the graph's uploaded files.
    await asyncio.to_thread(_require_document_admin, creds[1], graphname)
    max_files = int(graphrag_config.get("schema_max_sample_files", 5))
    max_total_mb = int(graphrag_config.get("schema_max_total_mb", 50))
    max_total_bytes = max_total_mb * 1024 * 1024

    skip_set: set[str] = set()
    if skip:
        skip_set = {os.path.basename(s.strip()) for s in skip.split(",") if s.strip()}

    accepted = [f for f in files if os.path.basename(f.filename or "") not in skip_set]
    if len(accepted) > max_files:
        raise HTTPException(
            status_code=400,
            detail=f"Too many files: got {len(accepted)}, max is {max_files}.",
        )
    if not accepted:
        raise HTTPException(status_code=400, detail="No files supplied.")

    acquired = await asyncio.to_thread(
        acquire_graph_lock, graphname, "schema_extraction"
    )
    if not acquired:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Graph '{graphname}' is already running schema extraction "
                "or another ingest operation. Please wait and try again."
            ),
        )

    try:
        _sweep_legacy_schema_subdirs(graphname)

        upload_dir = graph_docs.source_dir(graphname, graph_docs.UPLOADS)
        os.makedirs(upload_dir, exist_ok=True)
        temp_folder = graph_docs.converted_dir(graphname, graph_docs.UPLOADS)
        os.makedirs(temp_folder, exist_ok=True)

        if not overwrite:
            existing = [
                os.path.basename(f.filename or "")
                for f in accepted
                if os.path.exists(
                    os.path.join(upload_dir, os.path.basename(f.filename or ""))
                )
            ]
            if existing:
                return {
                    "status": "conflict",
                    "message": (
                        "Some files already exist. Resend with overwrite=true "
                        "to replace them, or with skip=<filename,...> to drop "
                        "specific files from the upload set."
                    ),
                    "existing_files": existing,
                }

        saved_basenames: list[str] = []
        total_bytes = 0
        for f in accepted:
            data = await f.read()
            total_bytes += len(data)
            if total_bytes > max_total_bytes:
                raise HTTPException(
                    status_code=400,
                    detail=f"Total upload exceeds {max_total_mb} MB cap.",
                )
            safe_name = os.path.basename(f.filename or "sample")
            if safe_name in saved_basenames:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Duplicate filename '{safe_name}' in upload set. "
                        "Rename one of the files and try again."
                    ),
                )

            # On overwrite, drop the cached JSONL so the new bytes
            # are re-converted instead of silently reusing the stale
            # extract.
            if overwrite:
                cached_jsonl = os.path.join(temp_folder, graph_docs.converted_name(safe_name))
                if os.path.exists(cached_jsonl):
                    try:
                        os.remove(cached_jsonl)
                    except OSError as exc:
                        logger.warning(
                            f"Could not remove cached jsonl {cached_jsonl}: {exc}"
                        )

            target = os.path.join(upload_dir, safe_name)
            with open(target, "wb") as out:
                out.write(data)
            saved_basenames.append(safe_name)

        extractor = TextExtractor()
        try:
            # Restrict the conversion walk to just this request's files
            # so unrelated files that already live in ``upload_dir`` from
            # earlier uploads are not re-converted.
            result = await extractor._process_folder_async(
                upload_dir, graphname, temp_folder,
                filenames=saved_basenames,
            )
        except Exception as exc:
            raise HTTPException(
                status_code=400,
                detail=f"Text extraction failed: {exc}",
            )

        # A file that failed to convert has no JSONL, so naming it in the
        # schema-extraction step would fail that whole step. Report it here and
        # hand on only the files that converted.
        failures = failed_extractions(result)
        converted = [n for n in saved_basenames if n not in failures]
        if failures and not converted:
            raise HTTPException(status_code=400, detail=describe_failures(failures))

        LogWriter.info(
            f"Converted sample files for {graphname}: "
            f"{len(accepted)} uploaded, {result.get('num_documents', 0)} docs in JSONL, "
            f"{len(failures)} failed"
        )
        return {
            "status": "success",
            "graphname": graphname,
            "saved_files": converted,
            "skipped_files": sorted(skip_set),
            "failed_files": [
                {"file": name, "error": reason}
                for name, reason in sorted(failures.items())
            ],
            "num_documents": result.get("num_documents", 0),
        }
    finally:
        await asyncio.to_thread(release_graph_lock, graphname, "schema_extraction")


@router.post(route_prefix + "/{graphname}/extract_schema_from_jsonl")
def extract_schema_from_jsonl(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
    payload: Annotated[dict | None, Body()] = None,
):
    """
    Step 2/2 of the sample-doc schema extraction flow:

    Read the previously-converted JSONLs (from ``convert_sample_files``)
    and run the schema-extraction LLM over them. Returns the proposed
    domain schema as GSQL plus a structured proposal dict for the
    form-mode editor.

    Body:
        ``{"filenames": ["report1.pdf", "report2.docx"]}``
    The endpoint reads the converted JSONL of each listed name. ``filenames`` is required and must be a
    non-empty list — every sample file the caller wants fed to the
    schema-extraction LLM must be named explicitly.

    Concurrent schema-extraction requests against the same graph are
    rejected with 409 — only one runs at a time.
    """
    # The samples are the graph's uploaded files.
    _require_document_admin(creds[1], graphname)
    requested = []
    if isinstance(payload, dict):
        requested = payload.get("filenames") or []
    if not requested:
        raise HTTPException(
            status_code=400,
            detail=(
                "No sample files specified. Pass 'filenames' as a non-empty "
                "list naming each previously-converted sample to feed the "
                "schema-extraction LLM."
            ),
        )

    acquired = acquire_graph_lock(graphname, "schema_extraction")
    if not acquired:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Graph '{graphname}' is already running schema extraction "
                "or another ingest operation. Please wait and try again."
            ),
        )

    try:
        temp_folder = graph_docs.converted_dir(graphname, graph_docs.UPLOADS)
        if not os.path.isdir(temp_folder):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"No converted JSONLs found for graph {graphname}. "
                    "Run convert_sample_files first."
                ),
            )

        jsonl_paths = []
        missing_jsonls = []
        for name in requested:
            p = os.path.join(temp_folder, graph_docs.converted_name(os.path.basename(name)))
            if os.path.exists(p):
                jsonl_paths.append(p)
            else:
                missing_jsonls.append(name)
        if missing_jsonls:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Converted JSONL not found for: "
                    + ", ".join(missing_jsonls)
                    + ". Run convert_sample_files first for those files."
                ),
            )

        samples: list[dict] = []
        for jp in jsonl_paths:
            with open(jp, "r", encoding="utf-8") as jf:
                for line in jf:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        samples.append(json.loads(line))
                    except json.JSONDecodeError:
                        pass

        if not samples:
            raise HTTPException(
                status_code=400,
                detail="No extractable text in the converted files.",
            )

        # Optional structured hints from the UI (TagInput chips). Each
        # hint is ``{"name": str, "description": str}``. Backend ignores
        # malformed entries silently — names are validated client-side.
        vertex_hints = (payload or {}).get("vertex_hints") if isinstance(payload, dict) else None
        edge_hints = (payload or {}).get("edge_hints") if isinstance(payload, dict) else None

        LogWriter.info(
            f"Running schema extraction LLM for {graphname} "
            f"({len(jsonl_paths)} JSONLs, {len(samples)} doc parts, "
            f"{len(vertex_hints or [])} vertex hints, {len(edge_hints or [])} edge hints)"
        )
        llm_service = get_llm_service(get_chat_config(graphname))
        gsql_text, rendered_prompt = schema_extraction_mod.extract_schema_gsql(
            llm_service, samples,
            vertex_hints=vertex_hints, edge_hints=edge_hints,
        )
        proposal = schema_utils_mod.parse_gsql_schema(gsql_text)
        proposal.drop_dangling_pairs()
        return {
            "status": "success",
            "graphname": graphname,
            "schema_gsql": gsql_text,
            "preview_gsql": schema_utils_mod.emit_preview_gsql(proposal),
            "proposal": proposal.to_dict(),
            "summary": schema_utils_mod.summarize(proposal),
            # The fully-rendered prompt (default + suggested-types block).
            # The UI saves this verbatim as the per-graph override after a
            # successful initialize_graph so the addendum survives the
            # session.
            "rendered_prompt": rendered_prompt,
        }
    finally:
        release_graph_lock(graphname, "schema_extraction")


@router.post(route_prefix + "/{graphname}/rebuild_graph")
async def forceupdate(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
    bg_tasks: BackgroundTasks,
):
    """
    Force update/refresh of a GraphRAG knowledge graph.
    This triggers the ECC (Eventual Consistency Checker) service to rebuild the graph.
    Only ONE rebuild can run at a time across all graphs (resource-intensive operation).
    Uses HTTP Basic Authentication to get credentials.
    
    The lock is held until ALL 4 stages complete:
    1. Doc Processing (chunk, embed, extract)
    2. Type Processing
    3. Entity Processing (resolution)
    4. Community Processing (detection & summarization)
    """
    # Check if another graph is already rebuilding
    currently_rebuilding = get_rebuilding_graph()
    if currently_rebuilding and currently_rebuilding != graphname:
        raise HTTPException(
            status_code=409,
            detail=f"Graph '{currently_rebuilding}' is currently being rebuilt. Only one rebuild allowed at a time."
        )

    # Reject if a per-graph operation (migration repair, schema
    # extraction, ingest job creation) is currently holding the graph
    # lock — running INSTALL QUERY ALL concurrently with a rebuild's
    # query install would deadlock on TG's catalog lock.
    current_op = get_current_operation(graphname)
    if current_op and current_op not in ("rebuild",):
        raise HTTPException(
            status_code=409,
            detail=f"Graph '{graphname}' is currently busy with '{current_op}'. "
                   f"Wait for it to finish before triggering a rebuild."
        )

    # Try to acquire global rebuild lock (async, non-blocking)
    if not await acquire_rebuild_lock(graphname):
        currently_rebuilding = get_rebuilding_graph()
        raise HTTPException(
            status_code=409,
            detail=f"Graph '{currently_rebuilding}' is currently being rebuilt. Only one rebuild allowed at a time."
        )
    
    # Extract credentials from the dependency
    creds = creds[1]
    auth_header = _ecc_auth_header(creds)

    ecc_base = graphrag_config.get("ecc", "http://graphrag-ecc:8001")
    ecc_update_url = f"{ecc_base}/{graphname}/graphrag/consistency_update"
    ecc_status_url = f"{ecc_base}/{graphname}/graphrag/rebuild_status"

    LogWriter.info(f"Sending ECC rebuild request to: {ecc_update_url}")

    # Background task to trigger rebuild, monitor completion, and release lock
    async def rebuild_and_monitor():
        try:
            # Step 1: Trigger the ECC rebuild (non-blocking)
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.get(ecc_update_url, headers={"Authorization": auth_header})
                if response.status_code not in [200, 202]:
                    LogWriter.error(f"ECC rebuild trigger failed for {graphname}: {response.status_code} - {response.text}")
                    return
            
            LogWriter.info(f"ECC rebuild triggered for {graphname}, now monitoring status...")
            
            # Step 2: Poll ECC status until all 4 stages complete (non-blocking)
            max_wait_time = 7200  # 2 hours max
            poll_interval = 5  # Check every 5 seconds
            elapsed = 0
            
            while elapsed < max_wait_time:
                await asyncio.sleep(poll_interval)
                elapsed += poll_interval
                
                try:
                    async with httpx.AsyncClient(timeout=10.0) as client:
                        status_response = await client.get(
                            ecc_status_url,
                            headers={"Authorization": auth_header}
                        )
                    
                    if status_response.status_code == 200:
                        status_data = status_response.json()
                        is_running = status_data.get("is_running", False)
                        status = status_data.get("status", "unknown")

                        # Cache last known good response so the UI endpoint
                        # can fall back to it when ECC is too busy to respond.
                        if is_running and status_data.get("started_at"):
                            _last_ecc_status_cache[graphname] = status_data
                        
                        # Log every minute to avoid spam
                        if elapsed % 60 == 0:
                            LogWriter.info(f"ECC status for {graphname}: {status} (running={is_running}) - elapsed {elapsed}s")
                        
                        # Check if ALL stages are complete
                        if not is_running and status in ["completed", "failed", "idle"]:
                            LogWriter.info(f"ECC rebuild finished for {graphname} with status: {status} after {elapsed}s")
                            _last_ecc_status_cache.pop(graphname, None)
                            from supportai.keyword_index import recheck_keyword_index
                            recheck_keyword_index(graphname)
                            break
                    else:
                        LogWriter.warning(f"ECC status check returned {status_response.status_code} for {graphname}")
                        
                except Exception as e:
                    LogWriter.warning(f"Failed to check ECC status for {graphname}: {e}")
                    # Continue polling - ECC might still be working
            
            if elapsed >= max_wait_time:
                LogWriter.error(f"ECC rebuild monitoring timed out for {graphname} after {max_wait_time}s")
                _last_ecc_status_cache.pop(graphname, None)
                
        except Exception as e:
            LogWriter.error(f"Error during ECC rebuild monitoring for {graphname}: {e}")
            import traceback
            LogWriter.error(traceback.format_exc())
        finally:
            # Always drop cached status when monitoring ends (success,
            # timeout, or unexpected failure) so timeout fallbacks do
            # not keep reporting a stale rebuild as active.
            _last_ecc_status_cache.pop(graphname, None)
            # Release lock only after ALL stages complete (or timeout/error)
            release_rebuild_lock(graphname)
            LogWriter.info(f"Released global rebuild lock for {graphname}")
    
    bg_tasks.add_task(rebuild_and_monitor)
    return {"status": "submitted"}


@router.get(route_prefix + "/{graphname}/rebuild_status")
def get_rebuild_status(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    """
    Check if a GraphRAG rebuild is currently in progress for the specified graph.
    Returns the current status without triggering a new rebuild.
    Uses HTTP Basic Authentication to get credentials.
    """
    # Extract credentials from the dependency
    creds = creds[1]
    auth_header = _ecc_auth_header(creds)

    try:
        ecc_status_url = (
            graphrag_config.get("ecc", "http://graphrag-ecc:8001")
            + f"/{graphname}/graphrag/rebuild_status"
        )
        LogWriter.info(f"Checking ECC status at: {ecc_status_url}")

        response = httpx.get(
            ecc_status_url,
            headers={"Authorization": auth_header},
            timeout=30.0
        )
        
        if response.status_code == 200:
            return response.json()
        else:
            LogWriter.warning(f"ECC status check returned {response.status_code}")
            return {
                "graphname": graphname,
                "is_running": False,
                "status": "unknown",
                "error": f"ECC service returned status {response.status_code}"
            }
    except httpx.TimeoutException as e:
        # ECC is busy (heavy processing) - assume rebuild is still running.
        # Return the last cached status so the UI keeps started_at and stage.
        LogWriter.warning(f"ECC status check timed out (ECC may be busy): {str(e)}")
        cached = _last_ecc_status_cache.get(graphname, {})
        return {
            **cached,
            "graphname": graphname,
            "is_running": True,
            "status": cached.get("status", "unknown"),
            "error": "ECC is busy processing, status check timed out. Rebuild likely still in progress."
        }
    except Exception as e:
        LogWriter.error(f"Failed to check ECC status: {str(e)}")
        return {
            "graphname": graphname,
            "is_running": False,
            "status": "error",
            "error": str(e)
        }


def _check_ui_server_source(graphname: str, cfg: CreateIngestConfig) -> None:
    """Allow a ``server`` source only for the graph's own kept files.

    A ``data_path`` that is one of the graph's kept-file folders is turned
    into its ``source``; any other path is refused.
    """
    if (cfg.data_source or "").lower() != "server":
        return
    conf = dict(cfg.data_source_config or {})
    source = conf.get("source")
    path = conf.pop("data_path", None)
    if source is None and path:
        source = next(
            (s for s in graph_docs.all_sources()
             if os.path.realpath(path) == os.path.realpath(graph_docs.source_dir(graphname, s))),
            None,
        )
    if source not in graph_docs.all_sources():
        raise HTTPException(
            status_code=400,
            detail="Choose the stored files of this graph.",
        )
    conf["source"] = source
    cfg.data_source_config = conf


def _check_ui_server_load(graphname: str, loader_info: LoadingInfo) -> None:
    """Allow a ``server`` load only from the graph's own converted files."""
    ds = loader_info.data_source_id
    if not isinstance(ds, dict) or ds.get("data_source") != "server":
        return
    path = ds.get("data_path") or ""
    if not any(
        os.path.realpath(path) == os.path.realpath(graph_docs.converted_dir(graphname, s))
        for s in graph_docs.all_sources()
    ):
        raise HTTPException(
            status_code=400,
            detail="Only the converted files of this graph can be ingested.",
        )


@router.post(route_prefix + "/{graphname}/create_ingest")
def create_ingest(
    graphname: ValidGraphName,
    cfg: CreateIngestConfig,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    """
    Create an ingest configuration for a GraphRAG knowledge graph.
    This sets up the data source and load job configuration for document ingestion.
    Uses HTTP Basic Authentication to get credentials and create a connection.

    A ``server`` source names the graph's own kept files: ``source`` is
    ``uploads`` or ``downloads``, with optional ``filenames``. No other
    server folder is accepted.
    """
    _require_document_admin(creds[1], graphname)
    _check_ui_server_source(graphname, cfg)
    # Check if this graph is currently being rebuilt
    currently_rebuilding = get_rebuilding_graph()
    if currently_rebuilding == graphname:
        raise HTTPException(
            status_code=409,
            detail=f"Graph '{graphname}' is currently being rebuilt. Please wait for the rebuild to complete before ingesting documents."
        )
    
    # Acquire graph lock
    if not acquire_graph_lock(graphname, "create_ingest"):
        raise HTTPException(
            status_code=409,
            detail=f"Graph '{graphname}' is currently being processed by another operation. Please wait and try again."
        )
    
    try:
        # Extract credentials from the dependency (same pattern as other endpoints)
        creds = creds[1]
        auth = "Basic " + base64.b64encode(
            f"{creds.username}:{creds.password}".encode()
        ).decode()
        _, conn = ws_basic_auth(auth, graphname)

        # Create the ingest configuration. Converting the files is where the
        # model describes images, so the conversion is tracked as a run.
        LogWriter.info(f"Creating ingest configuration for graph: {graphname}")
        with run_usage.track_run(run_usage.CONVERSION, graphname) as usage:
            result = supportai.create_ingest(graphname, cfg, conn)

        return {**result, "usage": usage.summary()} if isinstance(result, dict) else result

    except HTTPException:
        raise
    except ExtractionError as e:
        # None of the uploaded files could be read — a problem with the input.
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        LogWriter.error(f"Error creating ingest configuration for graph {graphname}: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail=f"Failed to create ingest configuration: {str(e)}"
        )
    finally:
        release_graph_lock(graphname, "create_ingest")


@router.post(route_prefix + "/{graphname}/ingest")
def ingest(
    graphname: ValidGraphName,
    loader_info: LoadingInfo,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    """
    Run document ingestion for a GraphRAG knowledge graph.
    This processes documents from the configured data source and loads them into the graph.
    Uses HTTP Basic Authentication to get credentials and create a connection.
    """
    _require_document_admin(creds[1], graphname)
    _check_ui_server_load(graphname, loader_info)
    # Check if this graph is currently being rebuilt
    currently_rebuilding = get_rebuilding_graph()
    if currently_rebuilding == graphname:
        raise HTTPException(
            status_code=409,
            detail=f"Graph '{graphname}' is currently being rebuilt. Please wait for the rebuild to complete before ingesting documents."
        )
    
    # Acquire graph lock
    if not acquire_graph_lock(graphname, "ingest"):
        raise HTTPException(
            status_code=409,
            detail=f"Graph '{graphname}' is currently being processed by another operation. Please wait and try again."
        )
    
    try:
        # Extract credentials from the dependency (same pattern as other endpoints)
        creds = creds[1]
        auth = "Basic " + base64.b64encode(
            f"{creds.username}:{creds.password}".encode()
        ).decode()
        _, conn = ws_basic_auth(auth, graphname)

        # Run the ingestion
        LogWriter.info(f"Running ingestion for graph: {graphname}")
        result = supportai.ingest(graphname, loader_info, conn)

        return result

    except HTTPException:
        raise
    except Exception as e:
        LogWriter.error(f"Error running ingestion for graph {graphname}: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail=f"Failed to run ingestion: {str(e)}"
        )
    finally:
        release_graph_lock(graphname, "ingest")


@router.get(route_prefix + "/image_vertex/{graphname}/{image_id}")
async def serve_image_from_vertex(
    graphname: ValidGraphName,
    image_id: str,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    """
    Serve an image directly from the TigerGraph Image vertex.
    
    This endpoint uses standard HTTP Basic Authentication (same pattern as other endpoints).
    The endpoint fetches the base64 encoded image data from the Image vertex
    and returns it as an image response with the appropriate content type.
    
    Example URL: /ui/image_vertex/{graphname}/{image_id}
    """
    from fastapi.responses import Response
    
    try:
        # Extract credentials from the dependency (same pattern as graph_query and other endpoints)
        creds = creds[1]
        auth = "Basic " + base64.b64encode(
            f"{creds.username}:{creds.password}".encode()
        ).decode()
        _, conn = ws_basic_auth(auth, graphname)
        
        LogWriter.info(f"Serving image {image_id} from graph {graphname}")

        # Fetch the Image vertex by ID
        image_vertices = conn.getVerticesById('Image', [image_id.lower()])
        
        if not image_vertices:
            raise HTTPException(status_code=404, detail=f"Image not found: {image_id}")
        
        image_vertex = image_vertices[0]
        image_data_b64 = image_vertex['attributes'].get('image_data', '')
        image_format = image_vertex['attributes'].get('image_format', 'jpg')
        
        if not image_data_b64:
            raise HTTPException(status_code=404, detail=f"No image data for: {image_id}")
        
        # Decode base64 to bytes
        image_bytes = base64.b64decode(image_data_b64)
        
        # Determine content type
        content_type_map = {
            'jpg': 'image/jpeg',
            'jpeg': 'image/jpeg',
            'png': 'image/png',
            'gif': 'image/gif',
            'webp': 'image/webp'
        }
        content_type = content_type_map.get(image_format.lower(), 'image/jpeg')
        
        # Return image as Response
        return Response(content=image_bytes, media_type=content_type)
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error serving image {image_id} from graph {graphname}: {e}")
        raise HTTPException(status_code=500, detail=f"Error serving image: {str(e)}")


@router.get(route_prefix + "/user/{user_id}")
async def get_user_conversations(
    user_id: str,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    creds = creds[1]
    try:
        async with httpx.AsyncClient() as client:
            res = await client.get(
                f"{graphrag_config['chat_history_api']}/user/{_path_part(user_id)}",
                headers={"Authorization": _chat_history_auth_header(creds)},
            )
            res.raise_for_status()
    except httpx.HTTPStatusError as e:
        logger.error(f"HTTP error occurred: {e}")
        raise HTTPException(status_code=e.response.status_code, detail="Failed to fetch conversations")
    except Exception as e:
        exc = traceback.format_exc()
        logger.debug_pii(
            f"/ui/user/{user_id} request_id={req_id_cv.get()} Exception Trace:\n{exc}"
        )
        raise e

    return res.json()


@router.get(route_prefix + "/roles")
async def get_user_roles(
    credentials: Annotated[HTTPBasicCredentials, Depends(ui_creds)]
):
    roles, graph_roles, _ = _get_user_role_details(
        credentials.username, credentials.password
    )
    return {"roles": roles, "graph_roles": graph_roles}


@router.get(route_prefix + "/conversation/{conversation_id}")
async def get_conversation_contents(
    conversation_id: str,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    creds = creds[1]
    try:
        async with httpx.AsyncClient() as client:
            res = await client.get(
                f"{graphrag_config['chat_history_api']}/conversation/{_path_part(conversation_id)}",
                headers={"Authorization": _chat_history_auth_header(creds)},
            )
            res.raise_for_status()
    except httpx.HTTPStatusError as e:
        logger.error(f"HTTP error occurred: {e}")
        raise HTTPException(status_code=e.response.status_code, detail="Failed to fetch the conversation")
    except Exception as e:
        exc = traceback.format_exc()
        logger.debug_pii(
            f"/conversation/{conversation_id} request_id={req_id_cv.get()} Exception Trace:\n{exc}"
        )
        raise e

    return _decrypted(res.json())

@router.get(route_prefix + "/get_feedback")
async def get_conversation_feedback(
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    creds = creds[1]
    try:
        async with httpx.AsyncClient() as client:
            res = await client.get(
                f"{graphrag_config['chat_history_api']}/get_feedback",
                headers={"Authorization": _chat_history_auth_header(creds)},
            )
            res.raise_for_status()
    except httpx.HTTPStatusError as e:
        logger.error(f"HTTP error occurred: {e}")
        raise HTTPException(status_code=e.response.status_code, detail="Failed to fetch feedback")
    except Exception as e:
        exc = traceback.format_exc()
        logger.debug_pii(
            f"/get_feedback request_id={req_id_cv.get()} Exception Trace:\n{exc}"
        )
        raise HTTPException(status_code=500, detail="Internal server error")

    return _decrypted(res.json())


@router.delete(route_prefix + "/conversation/{conversation_id}")
async def delete_conversation(
    conversation_id: str,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    """Delete a conversation and all its messages."""
    creds = creds[1]
    try:
        async with httpx.AsyncClient() as client:
            res = await client.delete(
                f"{graphrag_config['chat_history_api']}/conversation/{_path_part(conversation_id)}",
                headers={"Authorization": _chat_history_auth_header(creds)},
            )
            res.raise_for_status()
    except httpx.HTTPStatusError as e:
        logger.error(f"HTTP error occurred: {e}")
        raise HTTPException(status_code=e.response.status_code, detail="Failed to delete conversation")
    except Exception as e:
        exc = traceback.format_exc()
        logger.debug_pii(
            f"/conversation/{conversation_id} DELETE request_id={req_id_cv.get()} Exception Trace:\n{exc}"
        )
        raise HTTPException(status_code=500, detail="Internal server error")

    return {"message": "Conversation deleted successfully"}


async def emit_progress(agent: TigerGraphAgent, ws: WebSocket):
    # loop on q until done token emit events through ws
    msg = None
    pop = asyncer.asyncify(agent.q.pop)

    while msg != DONE:
        msg = await pop()
        if msg is not None and msg != DONE:
            message = AgentProgess(
                content=msg,
                response_type=ResponseType.PROGRESS,
            )
            if ws:
                await ws.send_text(message.model_dump_json())
            else:
                return message.model_dump_json()


# When agent execution fails, non-superadmins get a generic message;
# superadmins additionally see the exception's root cause so they can
# diagnose backend failures (e.g. an LLM provider quota/auth error)
# without exposing internals to regular users. The full stack stays out
# of the chat bubble. See GML-2136.
# Matches the trace-log read gate (get_trace_log) so error-detail and
# trace visibility share one definition of "superadmin".
SUPERADMIN_ROLES = {"superuser"}


def _is_superadmin(global_roles: list[str]) -> bool:
    return any(r in SUPERADMIN_ROLES for r in (global_roles or []))


def _root_error(e: BaseException) -> BaseException:
    """The underlying error. asyncio.TaskGroup wraps a failing sub-task in an
    ExceptionGroup whose message is only "unhandled errors in a TaskGroup
    (N sub-exception(s))"."""
    while isinstance(e, BaseExceptionGroup) and e.exceptions:
        e = e.exceptions[0]
    return e


def _trace_error_text(e: BaseException) -> str:
    """The error as recorded in the trace log."""
    e = _root_error(e)
    return f"{type(e).__name__}: {e}"


def _agent_error_text(e: Exception, is_superadmin: bool = False) -> str:
    e = _root_error(e)
    from data_encryption import Locked
    if isinstance(e, Locked):
        return ("The agent memory of this graph is locked. "
                "An admin must provide the encryption key.")
    error_msg = str(e)
    if "does not exist" in error_msg or "not found" in error_msg.lower():
        return f"Error: {error_msg}. Please check the knowledge graph name and try again."
    generic = (
        "GraphRAG had an issue answering your question. "
        "Please try again, or rephrase your question with more specific "
        "information or a narrower scope."
    )
    # Never return raw exception text to the client. It can carry sensitive
    # configuration, URLs, request fragments, or credentials, and the chat
    # response is persisted to conversation history. Admins instead get a
    # reference ID that correlates to the full detail in the protected server
    # logs (logged here at ERROR so the mapping is guaranteed).
    if is_superadmin and error_msg:
        ref = req_id_cv.get() or "n/a"
        logger.error(f"agent error [ref={ref}]: {error_msg}")
        return f"{generic}\n\n(Admin reference ID: {ref}. The trace log and the server logs show the error.)"
    return generic


async def run_agent(
    agent: TigerGraphAgent,
    data: str,
    conversation_history: list[dict[str, str]],
    graphname,
    ws: WebSocket,
    is_superadmin: bool = False,
) -> GraphRAGResponse:
    resp = GraphRAGResponse(
        natural_language_response="", answered_question=False, response_type="inquiryai"
    )
    a_question_for_agent = asyncer.asyncify(agent.question_for_agent)
    try:
        # start agent and sample from Q to emit progress

        async with asyncio.TaskGroup() as tg:
            # run agent
            a_resp = tg.create_task(
                # TODO: make num mesages in history configureable
                a_question_for_agent(data, conversation_history[-4:])
            )
            # sample Q and emit events (only a WebSocket caller gets progress)
            if ws:
                tg.create_task(emit_progress(agent, ws))
        pmetrics.llm_success_response_total.labels(embedding_service.model_name).inc()
        resp = a_resp.result()
        if ws:
            agent.q.clear()

    except MapQuestionToSchemaException as e:
        resp.natural_language_response = (
            NO_ANSWER
        )
        resp.query_sources = {}
        resp._error = _trace_error_text(e)
        resp.answered_question = False
        LogWriter.warning(
            f"/{graphname}/ui/chat request_id={req_id_cv.get()} agent execution failed due to MapQuestionToSchemaException"
        )
        pmetrics.llm_query_error_total.labels(embedding_service.model_name).inc()
        exc = traceback.format_exc()
        logger.debug_pii(
            f"/{graphname}/ui/chat request_id={req_id_cv.get()} Exception Trace:\n{exc}"
        )
    except Exception as e:
        resp.natural_language_response = _agent_error_text(e, is_superadmin)
        # Preserve the steps the agent completed before failing so the
        # (superuser-only) trace log shows how far it got, and the
        # error that stopped it.
        partial_steps = getattr(agent, "_last_agent_steps", None)
        resp.query_sources = {"agent_steps": partial_steps} if partial_steps else {}
        resp._error = _trace_error_text(e)
        resp.answered_question = False
        LogWriter.warning(
            f"/{graphname}/ui/chat request_id={req_id_cv.get()} agent execution failed due to exception: {e}"
        )
        exc = traceback.format_exc()
        logger.debug_pii(
            f"/{graphname}/ui/chat request_id={req_id_cv.get()} Exception Trace:\n{exc}"
        )
        pmetrics.llm_query_error_total.labels(embedding_service.model_name).inc()

    return resp


async def load_conversation_history(
    conversation_id: str, usr_creds: HTTPBasicCredentials
) -> list[dict[str, str]]:
    """
    Load conversation history from the chat history service.
    Returns a list of dicts with 'query', 'response', 'create_ts', and 'update_ts' keys.
    """
    if not conversation_id or conversation_id == "new":
        return []

    ch = graphrag_config.get("chat_history_api")
    if ch is None:
        LogWriter.info("chat-history not enabled, returning empty history")
        return []

    headers = {"Authorization": _chat_history_auth_header(usr_creds)}
    try:
        async with httpx.AsyncClient() as client:
            res = await client.get(
                f"{ch}/conversation/{_path_part(conversation_id)}",
                headers=headers,
            )
            res.raise_for_status()
            conversation_data = _decrypted(res.json())
            # Convert conversation messages to the format expected by the agent
            history = []
            for msg in conversation_data:
                if msg.get("role") == "user":
                    # Find the corresponding system response
                    for response_msg in conversation_data:
                        if (response_msg.get("role") == "system" and 
                            response_msg.get("parent_id") == msg.get("message_id")):
                            history.append({
                                "query": msg.get("content", ""),
                                "response": response_msg.get("content", ""),
                                "create_ts": response_msg.get("create_ts"),
                                "update_ts": response_msg.get("update_ts"),
                            })
                            break
            
            LogWriter.info(f"Loaded {len(history)} conversation history entries for conversation {conversation_id}")
            return history
            
    except Exception as e:
        exc = traceback.format_exc()
        logger.debug_pii(f"Error loading conversation history for {conversation_id}\nException Trace:\n{exc}")
        LogWriter.warning(f"Failed to load conversation history for {conversation_id}: {e}")
        return []


async def write_message_to_history(
    message: Message, usr_creds: HTTPBasicCredentials
):
    ch = graphrag_config.get("chat_history_api")
    if ch is not None:
        import data_encryption
        try:
            payload = _encrypted_message(message)
        except data_encryption.Locked:
            LogWriter.warning("chat history is locked (encryption key missing); "
                              "the message is not saved")
            return
        headers = {"Authorization": _chat_history_auth_header(usr_creds)}
        try:
            async with httpx.AsyncClient() as client:
                res = await client.post(
                    f"{ch}/conversation", headers=headers, json=payload
                )
                res.raise_for_status()
        except Exception:  # catch all exceptions to log them, but don't raise
            exc = traceback.format_exc()
            logger.debug_pii(f"Error writing chat history\nException Trace:\n{exc}")

    else:
        LogWriter.info(f"chat-history not enabled. chat-history url: {ch}")

# Recognized agentic orchestrator styles. A value routed to the agentic engine
# that is not one of these (e.g. a classic retriever name like "hybrid") would
# otherwise be silently coerced into a bogus style, so it is normalized instead.
_AGENT_STYLES = {"auto", "planned", "reactive", "react"}


def _chat_agent(graphname, conn, use_cypher, mode, value, ws=None, conversation_id=None, user=None):
    """Build the chat agent from one menu selection.

    ``mode`` (``"agentic"`` | ``"classic"`` | ``None`` → graph config) picks the
    engine; ``value`` is the single menu value — the agent style (``"auto"`` |
    ``"planned"`` | ``"reactive"``) when agentic, or the retriever (``"auto"`` |
    a name) when classic.

    ``value`` is overloaded, so it is validated against the *resolved* engine
    before use — a value belonging to the other engine is never mis-mapped
    (e.g. a classic retriever name reaching the agentic orchestrator). When the
    caller sends no ``mode``, a non-``auto`` value that isn't an agent style is
    treated as a retriever and routed to the classic engine, preserving
    pre-agentic clients that selected a retriever via ``rag_method`` alone.
    """
    from common.config import get_agent_mode

    value = (value or "auto").strip()
    vlow = value.lower()
    resolved_mode = (mode or "").strip().lower()
    if resolved_mode not in ("agentic", "classic"):
        if vlow == "auto":
            resolved_mode = get_agent_mode(graphname)      # ambiguous -> graph config
        elif vlow in _AGENT_STYLES:
            resolved_mode = "agentic"                       # an agent style implies agentic
        else:
            resolved_mode = "classic"                       # a retriever name implies classic

    if resolved_mode == "classic":
        # Classic side maps an unknown value to its default retriever.
        retriever, style = value, "auto"
    else:
        # Only a real agent style reaches the orchestrator; else fall back.
        retriever, style = "auto", (value if vlow in _AGENT_STYLES else "auto")

    # Login sentinels (API token, GSQL secret) are shared by every token
    # user; they never identify whose agent memory to use.
    # "" tells the agent there is no known user (None would make it derive
    # one from the connection, which for a token is not the caller).
    if not user or user == _UI_TOKEN_SENTINEL or user.startswith("__GSQL__"):
        user = ""
    return make_agent(
        graphname, conn, use_cypher, ws=ws, mode=resolved_mode,
        supportai_retriever=retriever, agent_style=style,
        conversation_id=conversation_id, user=user,
    )


def _select_message_fields(message: Message, include_fields: str | None) -> Message:
    """Trim optional fields from the response copy of a chat message.

    By default the response carries the answer envelope only. ``include_fields``
    is a comma-separated list; pass ``query_sources`` (or ``all``) to include the
    supporting sources / trace. The persisted message keeps the full set
    regardless — only the returned payload is trimmed.
    """
    requested = {f.strip().lower() for f in (include_fields or "").split(",") if f.strip()}
    if "all" in requested:
        return message
    out = message.model_copy()
    if "query_sources" not in requested:
        out.query_sources = None
    return out


@router.get(route_prefix + "/{graphname}/query")
async def graph_query(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
    q: str | None = None,
    rag_pattern: str | None = None,
    mode: str | None = None,
    conversation_id: str | None = None,
    include_fields: str | None = None,
):
    is_superadmin = _is_superadmin(creds[0])
    creds = creds[1]
    auth_header = "Basic " + base64.b64encode(
        f"{creds.username}:{creds.password}".encode()
    ).decode()
    _, conn = ws_basic_auth(auth_header, graphname)
    try:
        # Load conversation history if conversation_id is provided
        conversation_history = await load_conversation_history(conversation_id, creds) if conversation_id else []

        # Use provided conversation ID or generate new one
        if not conversation_id or conversation_id == "new":
            convo_id = str(uuid.uuid4())
            LogWriter.info(f"Starting new conversation with ID: {convo_id}")
        else:
            convo_id = conversation_id
            LogWriter.info(f"Continuing conversation with ID: {convo_id}")

        # create agent from the menu selection (engine + style/retriever)
        # Agent memory is per user: resolve token/secret logins to the real
        # TigerGraph identity (as the chat WebSocket does). If that fails,
        # the agent gets no user and keeps no memory.
        try:
            _, _, agent_user = _get_user_role_details(creds.username, creds.password)
        except Exception:
            agent_user = None
        agent = _chat_agent(graphname, conn, get_use_cypher(graphname), mode, rag_pattern,
                            conversation_id=convo_id, user=agent_user)

        prev_id = None
        data = q

        # make message from data
        message = Message(
            conversation_id=convo_id,
            message_id=str(uuid.uuid4()),
            parent_id=prev_id,
            model=get_chat_config(graphname).get("llm_model", "unknown"),
            content=data,
            role=Role.USER,
        )
        # save message
        await write_message_to_history(message, creds)
        prev_id = message.message_id

        # generate response and keep track of response time
        start = time.monotonic()
        resp = await run_agent(
            agent, data, conversation_history, graphname, None,
            is_superadmin=is_superadmin,
        )
        elapsed = time.monotonic() - start

        # save message
        message = Message(
            conversation_id=convo_id,
            message_id=str(uuid.uuid4()),
            parent_id=prev_id,
            model=get_chat_config(graphname).get("llm_model", "unknown"),
            content=resp.natural_language_response,
            role=Role.SYSTEM,
            response_time=elapsed,
            answered_question=resp.answered_question,
            response_type=resp.response_type,
            query_sources=resp.query_sources,
        )
        await write_message_to_history(message, creds)
        await asyncio.to_thread(_save_trace_log, message.message_id, convo_id, data, resp, elapsed, creds.username)
        prev_id = message.message_id

        # reply — trim to the answer envelope unless extra fields were requested
        return _select_message_fields(message, include_fields).model_dump_json()
    except Exception as e:
        exc = traceback.format_exc()
        logger.debug_pii(
            f"/ui/{graphname}/query request_id={req_id_cv.get()} Exception Trace:\n{exc}"
        )
        raise e

@router.websocket(route_prefix + "/{graphname}/chat")
async def chat(
    graphname: ValidGraphName,
    websocket: WebSocket,
    rag_pattern: str | None = None,
    mode: str | None = None,
):
    """
    WebSocket endpoint for chat functionality with conversation history support.

    Expected message flow:
    1. Authentication: full Authorization header value, ``Basic <b64>``
       or ``Bearer <token>``.
    2. RAG pattern (e.g., "hybridsearch", "similaritysearch", etc.)
    3. Conversation ID (or "new" for new conversation)
    4. User messages
    """
    # Embedding store unavailable: WebSocket routes can't return an
    # HTTPException — ASGI requires the handshake to be sent (or the
    # connection explicitly closed) before the callable returns.
    await websocket.accept()

    # AUTH with proper error handling and timeout
    try:
        logger.info(f"WebSocket connected, waiting for authentication for graph: {graphname}")
        usr_auth = await asyncio.wait_for(websocket.receive_text(), timeout=10.0)
        logger.info(f"Received authentication data, length: {len(usr_auth)}")
        _, conn = ws_basic_auth(usr_auth, graphname)

        # If the embedding store is currently unavailable, advise the
        # client now that the caller is authenticated. The chat still
        # proceeds: agent paths that rely on graph traversal
        # (generate_function / generate_cypher / entity-relationship
        # retrieval) work without vector search, and the auto-mode
        # selector skips vector retrievers downstream. Only questions
        # that genuinely require a vector lookup return a graceful
        # per-question error through the synthesizer.
        if service_status["embedding_store"]["status"] != "ok":
            try:
                await websocket.send_json({
                    "notice": "vector_search_unavailable",
                    "status": service_status["embedding_store"]["status"],
                    "message": (
                        "Vector search is currently unavailable; graph "
                        "traversal questions still work and the service "
                        "will recover automatically."
                    ),
                })
            except Exception:
                pass
        # Extract the authenticated username for trace-log ownership
        # tracking. For sentinel logins (API token / secret) this is
        # the sentinel itself; we resolve to the real TG identity below.
        usr_creds = _parse_auth_header(usr_auth)
        ws_is_superadmin = False
        try:
            ws_global_roles, _, ws_username = _get_user_role_details(
                usr_creds.username, usr_creds.password
            )
            ws_is_superadmin = _is_superadmin(ws_global_roles)
        except Exception:
            ws_username = ""
        if not ws_username and not _is_shared_login_name(usr_creds.username):
            ws_username = usr_creds.username
        logger.info("Authentication successful")
    except asyncio.TimeoutError:
        logger.error("WebSocket authentication timeout - no credentials received")
        await websocket.close(code=1008, reason="Authentication timeout")
        return
    except WebSocketDisconnect:
        logger.info("WebSocket disconnected during authentication")
        return
    except Exception as e:
        logger.error(f"Authentication failed: {e}")
        try:
            await websocket.close(code=1008, reason="Authentication failed")
        except Exception:
            pass
        return

    # Get RAG pattern; default "auto" lets RetrieverSelector pick.
    rag_pattern = rag_pattern or "auto"

    # Get conversation ID
    try:
        conversation_id = await websocket.receive_text()
    except WebSocketDisconnect:
        logger.info("WebSocket disconnected before conversation ID received")
        return
    logger.info(
        f"WebSocket conversation_id received: {conversation_id or 'empty'} "
        f"(graph={graphname}, mode={mode or 'config'}, selection={rag_pattern})"
    )
    
    # Load conversation history if not a new conversation
    conversation_history = await load_conversation_history(conversation_id, usr_creds)
    
    # Use provided conversation ID or generate new one
    if conversation_id == "new" or not conversation_id:
        convo_id = str(uuid.uuid4())
        LogWriter.info(f"Starting new conversation with ID: {convo_id}")
    else:
        convo_id = conversation_id
        LogWriter.info(f"Continuing conversation with ID: {convo_id}")

    # Send conversation ID to frontend
    await websocket.send_text(json.dumps({"conversation_id": convo_id}))

    # create agent from the menu selection (engine + style/retriever)
    agent = _chat_agent(graphname, conn, get_use_cypher(graphname), mode, rag_pattern, ws=websocket,
                        conversation_id=convo_id, user=ws_username)
    # If Agent mode was requested but the model can't tool-call, make_agent
    # downgraded to the Classic engine — tell the user once.
    if getattr(agent, "engine_note", None):
        await websocket.send_text(json.dumps({"system_note": agent.engine_note}))

    prev_id = None
    try:
        while True:
            data = await websocket.receive_text()

            # make message from data
            message = Message(
                conversation_id=convo_id,
                message_id=str(uuid.uuid4()),
                parent_id=prev_id,
                model=get_chat_config(graphname).get("llm_model", "unknown"),
                content=data,
                role=Role.USER,
            )
            # save message
            await write_message_to_history(message, usr_creds)
            prev_id = message.message_id

            # generate response and keep track of response time
            start = time.monotonic()
            resp = await run_agent(
                agent, data, conversation_history, graphname, websocket,
                is_superadmin=ws_is_superadmin,
            )
            elapsed = time.monotonic() - start

            # save message
            message = Message(
                conversation_id=convo_id,
                message_id=str(uuid.uuid4()),
                parent_id=prev_id,
                model=get_chat_config(graphname).get("llm_model", "unknown"),
                content=resp.natural_language_response,
                role=Role.SYSTEM,
                response_time=elapsed,
                answered_question=resp.answered_question,
                response_type=resp.response_type,
                query_sources=resp.query_sources,
            )
            await write_message_to_history(message, usr_creds)
            await asyncio.to_thread(_save_trace_log, message.message_id, convo_id, data, resp, elapsed, ws_username)
            prev_id = message.message_id

            # reply
            await websocket.send_text(message.model_dump_json())

            # append message to history
            conversation_history.append(
                {"query": data, "response": resp.natural_language_response}
            )
    except WebSocketDisconnect as e:
        close_code = getattr(e, "code", None)
        close_reason = getattr(e, "reason", None)
        logger.info(
            f"Websocket disconnected (code={close_code}, reason={close_reason})"
        )
    except Exception as e:
        exc = traceback.format_exc()
        logger.error(
            f"Websocket error (graph={graphname}, conversation_id={convo_id}): {e}\n{exc}"
        )
        await websocket.close()


# =====================================================
# File Upload Functionality for Server +Multi
# =====================================================

@router.get(route_prefix + "/{graphname}/upload_status")
async def get_upload_status(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    """Report whether a long-running upload/ingest operation is currently
    holding the graph's lock. The Document Ingestion dialog polls this
    on mount and during its lifetime so the Ingest button reflects
    server-side state even after the dialog is closed and reopened.

    Response::

        {
          "graphname": str,
          "processing": bool,
          "operation": "create_ingest" | "ingest" | "upload_files" |
                       "schema_extraction" | "rebuild" | null
        }
    """
    await asyncio.to_thread(_require_document_admin, creds[1], graphname)
    op = get_current_operation(graphname)
    # The rebuild lock is a separate (global) lock — surface it under the
    # same flag so the UI doesn't need a second endpoint.
    if op is None and get_rebuilding_graph() == graphname:
        op = "rebuild"
    return {
        "graphname": graphname,
        "processing": op is not None,
        "operation": op,
    }


@router.get(route_prefix + "/{graphname}/uploads/list")
async def list_uploaded_files(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    """
    List all files currently uploaded for a specific graphname.
    Returns file names, sizes, and upload dates.
    """
    await asyncio.to_thread(_require_document_admin, creds[1], graphname)
    try:
        upload_dir = graph_docs.source_dir(graphname, graph_docs.UPLOADS)
        
        if not os.path.exists(upload_dir):
            return {"graphname": graphname, "files": [], "total_files": 0, "total_size": 0}
        
        files_info = []
        total_size = 0
        
        # Subfolders come from folder uploads; each file is named by its path.
        for filename in graph_docs.walk_files(upload_dir):
            file_path = graph_docs.kept_file_path(graphname, graph_docs.UPLOADS, filename)
            if os.path.isfile(file_path):
                file_stat = os.stat(file_path)
                files_info.append({
                    "filename": filename,
                    "size": file_stat.st_size,
                    "modified": file_stat.st_mtime,
                })
                total_size += file_stat.st_size
        
        return {
            "graphname": graphname,
            "files": files_info,
            "total_files": len(files_info),
            "total_size": total_size,
        }
    
    except Exception as e:
        logger.error(f"Error listing files for graph {graphname}: {e}")
        raise HTTPException(status_code=500, detail=f"Error listing files: {str(e)}")


def _id_conflict_message(id_conflicts: dict) -> str:
    parts = [f"{name} (same as {', '.join(others)})" for name, others in id_conflicts.items()]
    return (
        "These files clash with other files: they have the same name when letter case "
        "is ignored, or one is the other's name with .jsonl added: "
        + "; ".join(parts)
        + ". Rename them, or delete the stored files first."
    )


@router.post(route_prefix + "/{graphname}/uploads/check")
async def check_upload_conflicts(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
    payload: Annotated[dict, Body(...)],
):
    """
    Pre-flight a planned upload: given a list of filenames, return which
    ones already exist for ``graphname``. The client can then prompt the
    user once and resend the actual bytes with ``overwrite=true`` or
    ``skip=<filename,...>`` — so a conflict response doesn't waste the
    upload bandwidth.

    Body:
        ``{"filenames": ["report.pdf", "transactions.csv", ...]}``
    Response:
        ``{"conflicts": ["report.pdf"], "id_conflicts": {"notes.md": ["downloads/Notes.md"]}}``

    ``id_conflicts`` lists planned files whose document id is the id of a
    different kept file; the upload refuses them.
    """
    await asyncio.to_thread(_require_document_admin, creds[1], graphname)
    requested = payload.get("filenames") or []
    if not isinstance(requested, list):
        raise HTTPException(
            status_code=400, detail="'filenames' must be a list of strings.",
        )

    upload_dir = graph_docs.source_dir(graphname, graph_docs.UPLOADS)
    id_conflicts = graph_docs.upload_id_conflicts(
        graphname, [n for n in requested if isinstance(n, str) and n]
    )
    if not os.path.isdir(upload_dir):
        return {"graphname": graphname, "conflicts": [], "id_conflicts": id_conflicts}

    conflicts = []
    for name in requested:
        if not isinstance(name, str) or not name:
            continue
        try:
            rel = graph_docs.safe_rel_path(name)
        except ValueError:
            continue
        if os.path.exists(graph_docs.kept_file_path(graphname, graph_docs.UPLOADS, rel)):
            conflicts.append(rel)
    return {"graphname": graphname, "conflicts": conflicts, "id_conflicts": id_conflicts}


@router.post(route_prefix + "/{graphname}/uploads")
async def upload_files(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
    files: list[UploadFile] = File(...),
    overwrite: bool = False,
    skip: str | None = None,
):
    """
    Upload one or multiple files for a specific graphname.
    Files are kept in the graph's uploads folder under configs/graph_docs.

    Parameters:
    - graphname: The graph name to associate files with
    - files: List of files to upload
    - overwrite: If False (default), will reject if any non-skipped file
      already exists (all-or-nothing conflict response). If True, replace
      existing files and drop their cached JSONLs so the next ingest
      re-converts the new bytes.
    - skip: Optional comma-separated list of filenames to silently drop
      from the upload set. Used after the client prompts the user on a
      pre-flight conflict and the user chose "skip" for a subset of
      files.

    Pre-flight via ``POST /uploads/check`` to avoid re-uploading bytes
    when a collision is hit.
    """
    await asyncio.to_thread(_require_document_admin, creds[1], graphname)
    # Acquire graph lock
    acquired = await asyncio.to_thread(acquire_graph_lock, graphname, "upload_files")
    if not acquired:
        raise HTTPException(
            status_code=409,
            detail=f"Graph '{graphname}' is currently being processed by another operation. Please wait and try again."
        )

    try:
        upload_dir = graph_docs.source_dir(graphname, graph_docs.UPLOADS)
        os.makedirs(upload_dir, exist_ok=True)
        temp_folder = graph_docs.converted_dir(graphname, graph_docs.UPLOADS)

        # A file's name may be a path (a folder upload keeps its
        # subfolders); it must stay inside the graph's uploads folder.
        def rel_name(name: str) -> str:
            try:
                return graph_docs.safe_rel_path(name)
            except ValueError:
                raise HTTPException(status_code=400, detail=f"Invalid file name: {name}")

        skip_set: set[str] = set()
        if skip:
            skip_set = {rel_name(s.strip()) for s in skip.split(",") if s.strip()}
        accepted = [f for f in files if rel_name(f.filename or "") not in skip_set]

        id_conflicts = graph_docs.upload_id_conflicts(
            graphname, [rel_name(f.filename or "") for f in accepted]
        )
        if id_conflicts:
            raise HTTPException(
                status_code=409,
                detail=_id_conflict_message(id_conflicts),
            )

        # Check for existing files if overwrite is False
        if not overwrite:
            existing_files = []
            for file in accepted:
                rel = rel_name(file.filename or "")
                if os.path.exists(graph_docs.kept_file_path(graphname, graph_docs.UPLOADS, rel)):
                    existing_files.append(rel)

            if existing_files:
                return {
                    "status": "conflict",
                    "message": (
                        "Some files already exist. Resend with overwrite=true "
                        "to replace them, or with skip=<filename,...> to drop "
                        "specific files from the upload set."
                    ),
                    "existing_files": existing_files,
                }

        # Save uploaded files
        uploaded_files = []
        total_size = 0

        for file in accepted:
            safe_name = rel_name(file.filename or "")
            file_path = graph_docs.kept_file_path(graphname, graph_docs.UPLOADS, safe_name)
            os.makedirs(os.path.dirname(file_path), exist_ok=True)

            # On overwrite, drop the cached JSONL so the next ingest
            # re-converts the new bytes instead of silently reusing the
            # stale extract.
            if overwrite and os.path.isdir(temp_folder):
                cached_jsonl = graph_docs.converted_path(graphname, graph_docs.UPLOADS, safe_name)
                if os.path.exists(cached_jsonl):
                    try:
                        os.remove(cached_jsonl)
                    except OSError as exc:
                        logger.warning(
                            f"Could not remove cached jsonl {cached_jsonl}: {exc}"
                        )

            # Write file to disk
            with open(file_path, "wb") as f:
                content = await file.read()
                f.write(content)
                file_size = len(content)
                total_size += file_size

            uploaded_files.append({
                "filename": safe_name,
                "size": file_size,
                "path": file_path,
            })

            logger.info(f"Uploaded file {safe_name} ({file_size} bytes) for graph {graphname}")

        return {
            "status": "success",
            "message": f"Successfully uploaded {len(uploaded_files)} file(s)",
            "graphname": graphname,
            "uploaded_files": uploaded_files,
            "skipped_files": sorted(skip_set),
            "total_size": total_size,
        }

    except HTTPException:
        raise
    except Exception as e:
        exc = traceback.format_exc()
        logger.error(f"Error uploading files for graph {graphname}: {e}")
        logger.debug_pii(f"Upload error trace:\n{exc}")
        raise HTTPException(status_code=500, detail=f"Error uploading files: {str(e)}")
    finally:
        await asyncio.to_thread(release_graph_lock, graphname, "upload_files")


@router.delete(route_prefix + "/{graphname}/uploads")
async def clear_uploaded_files(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
    filename: str | None = None,
):
    """
    Clear uploaded files for a specific graphname.
    
    Parameters:
    - graphname: The graph name whose files to clear
    - filename: If provided, only delete this specific file. Otherwise, delete all files.
    """
    await asyncio.to_thread(_require_document_admin, creds[1], graphname)
    try:
        upload_dir = graph_docs.source_dir(graphname, graph_docs.UPLOADS)
        
        if not os.path.exists(upload_dir):
            return {
                "status": "success",
                "message": f"No files found for graph {graphname}",
                "deleted_files": [],
            }
        
        deleted_files = []
        
        if filename:
            # Delete corresponding JSONL file from temp folder FIRST
            temp_folder = graph_docs.converted_dir(graphname, graph_docs.UPLOADS)
            try:
                # The name may be a path in a subfolder; it must stay inside
                # the graph's folder.
                file_path = graph_docs.kept_file_path(graphname, graph_docs.UPLOADS, filename)
                jsonl_file = graph_docs.converted_path(graphname, graph_docs.UPLOADS, filename)
            except ValueError:
                raise HTTPException(status_code=400, detail=f"Invalid file name: {filename}")
            if os.path.exists(temp_folder):

                if os.path.exists(jsonl_file):
                    graph_docs.remove_file(jsonl_file, temp_folder)
                    logger.info(f"Deleted corresponding JSONL file: {os.path.basename(jsonl_file)}")
                    
                    # If temp folder is now empty, remove it
                    if not os.listdir(temp_folder):
                        os.rmdir(temp_folder)
                        logger.info(f"Removed empty temp folder for graph {graphname}")
            
            # Then delete the raw file, and the subfolders it leaves empty
            if os.path.exists(file_path) and os.path.isfile(file_path):
                graph_docs.remove_file(file_path, graph_docs.source_dir(graphname, graph_docs.UPLOADS))
                deleted_files.append(filename)
                logger.info(f"Deleted file {filename} for graph {graphname}")
            else:
                raise HTTPException(status_code=404, detail=f"File {filename} not found")
        else:
            # Delete all files in the directory, subfolders included
            import shutil
            deleted_files = graph_docs.walk_files(upload_dir)
            shutil.rmtree(upload_dir, ignore_errors=True)
            
            # Also delete the entire temp folder for this graph
            temp_folder = graph_docs.converted_dir(graphname, graph_docs.UPLOADS)
            if os.path.exists(temp_folder):
                import shutil
                shutil.rmtree(temp_folder)
                logger.info(f"Deleted temp folder for graph {graphname}")
            
            logger.info(f"Deleted {len(deleted_files)} file(s) for graph {graphname}")
        
        return {
            "status": "success",
            "message": f"Successfully deleted {len(deleted_files)} file(s)",
            "graphname": graphname,
            "deleted_files": deleted_files,
        }
    
    except HTTPException:
        raise
    except Exception as e:
        exc = traceback.format_exc()
        logger.error(f"Error deleting files for graph {graphname}: {e}")
        logger.debug_pii(f"Delete error trace:\n{exc}")
        raise HTTPException(status_code=500, detail=f"Error deleting files: {str(e)}")


# Cloud Storage Download Endpoints

# Stored Files: the kept files of a graph and their state in the graph

_INGEST_JOB = "load_documents_content_json_with_images"
_SKIP_REASONS = {
    graph_docs.INGESTED: "The graph has the same content.",
    graph_docs.CHANGED: "The graph has other content for this file. Select Override to load it.",
    graph_docs.NOT_VERIFIED: "The graph has this file, but its content cannot be compared. Select Override to load it again.",
    graph_docs.OLDER_VERSION: "The graph has this file under its earlier name. Select Override to replace it.",
}


def _skip_reason(f) -> str:
    if f.state == graph_docs.CONFLICT:
        return (f"Same name as {', '.join(f.conflict_with)} when letter case is ignored. "
                "Rename or delete one of them.")
    return _SKIP_REASONS.get(f.state, "Not loaded.")


def _graph_document_rows(conn, has_versions: bool) -> dict:
    """``{doc_id: {"source_checksum": str, "outdated": bool}}`` for all
    Documents of the graph, outdated ones included."""
    select = (
        f"{graph_docs.CHECKSUM_ATTR},{graph_docs.OUTDATED_ATTR}" if has_versions else "epoch_added"
    )
    rows = conn.getVertices("Document", select=select) or []
    out = {}
    for row in rows:
        attrs = row.get("attributes") or {}
        out[str(row.get("v_id", "")).lower()] = {
            graph_docs.CHECKSUM_ATTR: attrs.get(graph_docs.CHECKSUM_ATTR) or "",
            graph_docs.OUTDATED_ATTR: bool(attrs.get(graph_docs.OUTDATED_ATTR)),
        }
    return out


def _kept_files_with_states(graphname: str, conn):
    has_versions = supportai.graph_has_document_versions(conn)
    files = graph_docs.list_kept_files(graphname)
    graph_docs.assign_states(files, _graph_document_rows(conn, has_versions), has_versions)
    return files, has_versions


def _selected_files(graphname: str, payload: dict) -> list[tuple[str, str]]:
    """``[(source, name)]`` from ``{"files": [{"source", "name"}]}``; each
    must be a kept file of the graph."""
    items = payload.get("files") if isinstance(payload, dict) else None
    if not isinstance(items, list) or not items:
        raise HTTPException(status_code=400, detail="Select at least one file.")
    out = []
    for item in items:
        source = (item or {}).get("source")
        name = (item or {}).get("name")
        try:
            path = graph_docs.kept_file_path(graphname, source, name)
            rel = graph_docs.safe_rel_path(name)
        except ValueError:
            raise HTTPException(status_code=400, detail=f"Unknown file: {name}")
        if not os.path.isfile(path):
            raise HTTPException(status_code=404, detail=f"File not found: {name}")
        key = (source, rel)
        if key not in out:
            out.append(key)
    return out


@router.get(route_prefix + "/{graphname}/documents")
def list_documents(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    """The kept files of the graph (uploads and downloads), each with its
    document ids and its state against the graph: not_ingested, ingested,
    changed, not_verified, older_version or conflict. ``counts`` has the
    number of files in each state; ``versions_ready`` says whether the graph
    has the document checksum schema."""
    _require_document_admin(creds[1], graphname)
    conn = get_db_connection_pwd_manual(graphname, creds[1].username, creds[1].password)
    files, has_versions = _kept_files_with_states(graphname, conn)
    return {
        "graphname": graphname,
        "files": [f.to_dict() for f in files],
        "counts": graph_docs.state_counts(files),
        "total": len(files),
        "versions_ready": has_versions,
    }


@router.get(route_prefix + "/{graphname}/run_usage")
def get_run_usage(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
):
    """The last run of each kind on the graph (ingest, conversion, rebuild,
    summaries): its time, model calls, tokens and cost."""
    _require_document_admin(creds[1], graphname)
    return {"graphname": graphname, "runs": run_usage.load_summaries(graphname)}


@router.post(route_prefix + "/{graphname}/documents/ingest")
def ingest_documents(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
    payload: Annotated[dict, Body(...)],
):
    """Load selected kept files into the graph (see ``_ingest_documents``).
    The response also has ``usage``: the time, model calls, tokens and cost
    of this ingest."""
    with run_usage.track_run(run_usage.INGEST, graphname) as usage:
        result = _ingest_documents(graphname, creds, payload)
    return {**result, "usage": usage.summary()}


def _delete_document_chunks(conn, doc_id: str) -> int:
    """Delete the chunks of a document (each DocumentChunk and its Content;
    their edges go with them) and return how many there were."""
    edges = conn.getEdges("Document", quote(str(doc_id), safe=""), edgeType="HAS_CHILD",
                          targetVertexType="DocumentChunk") or []
    ids = sorted({str(e.get("to_id")) for e in edges if e.get("to_id")})
    for i in range(0, len(ids), 500):
        batch = ids[i:i + 500]
        conn.delVerticesById("DocumentChunk", batch)
        conn.delVerticesById("Content", batch)
    if ids:
        LogWriter.info(f"Deleted {len(ids)} chunk(s) of document {doc_id} before it is processed again")
    return len(ids)


def _ingest_documents(graphname: str, creds, payload: dict) -> dict:
    """Load selected kept files into the graph.

    Body: ``{"files": [{"source": "uploads", "name": "a.pdf"}], "override": false}``

    Files that are not converted yet are converted first. A not_ingested file
    always loads. With ``override``, a changed or not_verified file loads its
    content again and its Document is marked for processing again, and an
    older_version file loads as a new Document that supersedes the old one
    (the old Document is kept and marked outdated). Ingested and conflict
    files never load. The document content is loaded only; a rebuild
    processes it.
    """
    _require_document_admin(creds[1], graphname)
    selected = _selected_files(graphname, payload)
    override = bool(payload.get("override", False))
    if get_rebuilding_graph() == graphname:
        raise HTTPException(
            status_code=409,
            detail=f"Graph '{graphname}' is being rebuilt. Wait for the rebuild to finish.",
        )
    if not acquire_graph_lock(graphname, "ingest"):
        current = get_current_operation(graphname) or "another operation"
        raise HTTPException(
            status_code=409,
            detail=f"Graph '{graphname}' is busy with '{current}'. Wait for it to finish, then try again.",
        )
    try:
        conn = get_db_connection_pwd_manual(graphname, creds[1].username, creds[1].password)
        failed: list[dict] = []

        # 1. Convert the selected files that have no converted file made
        # from their current bytes. An out-of-date converted file (the file
        # changed on disk since) is removed first, or conversion would reuse it.
        for source in graph_docs.all_sources():
            names = [
                n for s, n in selected
                if s == source and not graph_docs.conversion_is_current(graphname, source, n)
            ]
            if not names:
                continue
            for n in names:
                graph_docs.remove_file(graph_docs.converted_path(graphname, source, n),
                                       graph_docs.converted_dir(graphname, source))
            temp_folder = graph_docs.converted_dir(graphname, source)
            os.makedirs(temp_folder, exist_ok=True)
            result = TextExtractor().process_folder(
                graph_docs.source_dir(graphname, source), graphname, temp_folder, filenames=names,
            )
            for name, reason in (failed_extractions(result) or {}).items():
                failed.append({"source": source, "name": os.path.basename(name), "error": reason})

        # 2. Decide per file from its state.
        files, has_versions = _kept_files_with_states(graphname, conn)
        by_key = {(f.source, f.name): f for f in files}
        failed_keys = {(f["source"], f["name"]) for f in failed}
        to_load: list = []
        skipped: list[dict] = []
        for key in selected:
            f = by_key.get(key)
            if f is None or key in failed_keys:
                continue
            if not f.converted:
                failed.append({"source": f.source, "name": f.name, "error": "The file could not be converted."})
            elif f.state == graph_docs.NOT_INGESTED:
                to_load.append(f)
            elif f.state in graph_docs.OVERRIDE_STATES and override:
                if f.state == graph_docs.OLDER_VERSION and not has_versions:
                    skipped.append({
                        "source": f.source, "name": f.name, "state": f.state,
                        "reason": "Update the graph in the Migration Assistant to replace older versions.",
                    })
                else:
                    to_load.append(f)
            else:
                skipped.append({"source": f.source, "name": f.name, "state": f.state,
                                "reason": _skip_reason(f)})

        # 3. Load, one converted file per kept file.
        loaded: list[dict] = []
        for source in graph_docs.all_sources():
            group = [f for f in to_load if f.source == source]
            if not group:
                continue
            info = LoadingInfo(
                load_job_id=_INGEST_JOB,
                file_path="in_temp_storage",
                data_source_id={
                    "data_source": "server",
                    "data_source_id": "DocumentContent",
                    "data_path": graph_docs.converted_dir(graphname, source),
                    "files": [graph_docs.converted_name(f.name) for f in group],
                },
            )
            res = supportai.ingest(graphname, info, conn)
            by_jsonl = {r.get("jsonl_file"): r for r in res.get("ingested_files", [])}
            for f in group:
                r = by_jsonl.get(graph_docs.converted_name(f.name)) or {}
                if r.get("status") == "success":
                    loaded.append(f)
                else:
                    failed.append({"source": f.source, "name": f.name,
                                   "error": r.get("error") or "The file could not be loaded."})

        # 4. Mark overridden documents for processing again, and record
        #    superseded older versions. The chunks of the replaced text are
        #    deleted first: processing writes "<doc>_chunk_<i>" for the new
        #    text only, so a shorter new version would leave the old tail,
        #    and a superseded older version would still be searched.
        now = int(time.time())
        removed_chunks = 0
        for f in loaded:
            if f.state in (graph_docs.CHANGED, graph_docs.NOT_VERIFIED):
                for did in f.doc_ids:
                    removed_chunks += _delete_document_chunks(conn, did)
                    conn.upsertVertex("Document", did, {"epoch_processing": 0, "epoch_processed": 0})
            elif f.state == graph_docs.OLDER_VERSION and f.legacy_id:
                new_id = graph_docs.doc_id(f.name)
                removed_chunks += _delete_document_chunks(conn, f.legacy_id)
                conn.upsertVertex("Document", f.legacy_id, {graph_docs.OUTDATED_ATTR: True})
                conn.upsertEdge(
                    "Document", f.legacy_id, graph_docs.SUPERSEDED_BY, "Document", new_id,
                    {"epoch_added": now},
                )

        if removed_chunks:
            from supportai.keyword_index import invalidate_keyword_index
            invalidate_keyword_index(graphname)

        return {
            "graphname": graphname,
            "loaded": [{"source": f.source, "name": f.name, "state": f.state} for f in loaded],
            "skipped": skipped,
            "failed": failed,
        }
    finally:
        release_graph_lock(graphname, "ingest")


@router.post(route_prefix + "/{graphname}/documents/delete")
def delete_documents(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
    payload: Annotated[dict, Body(...)],
):
    """Delete selected kept files and their converted files. The documents
    in the graph do not change.

    Body: ``{"files": [{"source": "uploads", "name": "a.pdf"}]}``
    """
    _require_document_admin(creds[1], graphname)
    selected = _selected_files(graphname, payload)
    if not acquire_graph_lock(graphname, "delete_files"):
        current = get_current_operation(graphname) or "another operation"
        raise HTTPException(
            status_code=409,
            detail=f"Graph '{graphname}' is busy with '{current}'. Wait for it to finish, then try again.",
        )
    try:
        deleted = []
        for source, name in selected:
            graph_docs.remove_file(graph_docs.converted_path(graphname, source, name),
                                   graph_docs.converted_dir(graphname, source))
            graph_docs.remove_file(graph_docs.kept_file_path(graphname, source, name),
                                   graph_docs.source_dir(graphname, source))
            deleted.append({"source": source, "name": name})
        return {"graphname": graphname, "deleted": deleted}
    finally:
        release_graph_lock(graphname, "delete_files")


@router.post(route_prefix + "/{graphname}/documents/rename")
def rename_document_file(
    graphname: ValidGraphName,
    creds: Annotated[tuple[list[str], HTTPBasicCredentials], Depends(ui_basic_auth)],
    payload: Annotated[dict, Body(...)],
):
    """Rename a kept file in conflict, so that it gets its own document id.

    Body: ``{"source": "downloads", "name": "Report.pdf", "new_name": "report-2.pdf"}``

    The extension stays the same. The converted file is renamed with it, and
    its document ids follow the new name.
    """
    _require_document_admin(creds[1], graphname)
    payload = payload if isinstance(payload, dict) else {}
    source, name = payload.get("source"), payload.get("name")
    (source, name), = _selected_files(graphname, {"files": [{"source": source, "name": name}]})
    conflicts = graph_docs.id_conflicts(graph_docs.list_kept_files(graphname))
    if (source, name) not in conflicts:
        raise HTTPException(status_code=400, detail="Only a file in conflict can be renamed.")
    if not acquire_graph_lock(graphname, "rename_file"):
        current = get_current_operation(graphname) or "another operation"
        raise HTTPException(
            status_code=409,
            detail=f"Graph '{graphname}' is busy with '{current}'. Wait for it to finish, then try again.",
        )
    try:
        new = graph_docs.rename_kept_file(graphname, source, name, payload.get("new_name"))
    except graph_docs.RenameError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        release_graph_lock(graphname, "rename_file")
    return {"graphname": graphname, "source": source, "name": new}


@router.post(route_prefix + "/{graphname}/cloud/download")
async def download_from_cloud(
    graphname: ValidGraphName,
    credentials: Annotated[HTTPBasicCredentials, Depends(ui_creds)],
    request_body: dict = Body(...),
):
    """
    Download files from cloud storage (S3, GCS, or Azure) to local directory.
    
    Parameters:
    - graphname: The graph name to associate downloaded files with
    - request_body: JSON body containing:
      - provider: Cloud provider (s3, gcs, azure)
      - For S3: access_key, secret_key, bucket, region, prefix
      - For GCS: project_id, gcs_credentials_json, bucket, prefix
      - For Azure: account_name, account_key, container, prefix
    """
    await asyncio.to_thread(_require_document_admin, credentials, graphname)
    # Acquire graph lock
    acquired = await asyncio.to_thread(acquire_graph_lock, graphname, "download_from_cloud")
    if not acquired:
        raise HTTPException(
            status_code=409,
            detail=f"Graph '{graphname}' is currently being processed by another operation. Please wait and try again."
        )
    
    try:
        # Extract parameters from request body
        provider = request_body.get("provider")
        access_key = request_body.get("access_key")
        secret_key = request_body.get("secret_key")
        bucket = request_body.get("bucket")
        region = request_body.get("region")
        prefix = request_body.get("prefix", "")
        project_id = request_body.get("project_id")
        gcs_credentials_json = request_body.get("gcs_credentials_json")
        account_name = request_body.get("account_name")
        account_key = request_body.get("account_key")
        container = request_body.get("container")
        
        download_dir = graph_docs.source_dir(graphname, graph_docs.DOWNLOADS)
        os.makedirs(download_dir, exist_ok=True)
        
        downloaded_files = []
        
        if provider == "s3":
            # Import boto3 for S3
            try:
                import boto3
                from botocore.exceptions import ClientError
            except ImportError:
                raise HTTPException(
                    status_code=500,
                    detail="boto3 is not installed. Please install it to use S3 downloads."
                )
            
            if not all([access_key, secret_key, bucket, region]):
                raise HTTPException(
                    status_code=400,
                    detail="Missing S3 credentials: access_key, secret_key, bucket, and region are required"
                )
            
            # Create S3 client
            s3_client = boto3.client(
                's3',
                aws_access_key_id=access_key,
                aws_secret_access_key=secret_key,
                region_name=region
            )
            
            # List and download objects
            try:
                paginator = s3_client.get_paginator('list_objects_v2')
                pages = paginator.paginate(Bucket=bucket, Prefix=prefix or "")
                
                for page in pages:
                    if 'Contents' not in page:
                        continue
                    
                    for obj in page['Contents']:
                        key = obj['Key']
                        # Skip directories
                        if key.endswith('/'):
                            continue
                        
                        # Keep the key's path below the prefix's folder.
                        filename = graph_docs.cloud_rel_path(key, prefix)
                        if filename is None:
                            logger.warning(f"Skipped cloud object with an unsafe name: {key}")
                            continue
                        local_path = graph_docs.kept_file_path(graphname, graph_docs.DOWNLOADS, filename)
                        os.makedirs(os.path.dirname(local_path), exist_ok=True)
                        
                        # Download file
                        s3_client.download_file(bucket, key, local_path)
                        downloaded_files.append(filename)
                        logger.info(f"Downloaded {key} to {local_path}")
                
            except ClientError as e:
                logger.error(f"S3 download error: {e}")
                raise HTTPException(status_code=500, detail=f"S3 error: {str(e)}")
        
        elif provider == "gcs":
            # Import GCS client
            try:
                from google.cloud import storage
                from google.oauth2 import service_account
            except ImportError:
                raise HTTPException(
                    status_code=500,
                    detail="google-cloud-storage is not installed. Please install it to use GCS downloads."
                )
            
            if not all([project_id, gcs_credentials_json, bucket]):
                raise HTTPException(
                    status_code=400,
                    detail="Missing GCS credentials: project_id, gcs_credentials_json, and bucket are required"
                )
            
            try:
                # Parse credentials JSON
                creds_dict = json.loads(gcs_credentials_json)
                credentials = service_account.Credentials.from_service_account_info(creds_dict)
                
                # Create GCS client
                gcs_client = storage.Client(project=project_id, credentials=credentials)
                bucket_obj = gcs_client.bucket(bucket)
                
                # List and download blobs
                blobs = bucket_obj.list_blobs(prefix=prefix or "")
                
                for blob in blobs:
                    # Skip directories
                    if blob.name.endswith('/'):
                        continue
                    
                    # Keep the blob's path below the prefix's folder.
                    filename = graph_docs.cloud_rel_path(blob.name, prefix)
                    if filename is None:
                        logger.warning(f"Skipped cloud object with an unsafe name: {blob.name}")
                        continue
                    local_path = graph_docs.kept_file_path(graphname, graph_docs.DOWNLOADS, filename)
                    os.makedirs(os.path.dirname(local_path), exist_ok=True)
                    
                    # Download blob
                    blob.download_to_filename(local_path)
                    downloaded_files.append(filename)
                    logger.info(f"Downloaded {blob.name} to {local_path}")
                    
            except json.JSONDecodeError:
                raise HTTPException(status_code=400, detail="Invalid GCS credentials JSON")
            except Exception as e:
                logger.error(f"GCS download error: {e}")
                raise HTTPException(status_code=500, detail=f"GCS error: {str(e)}")
        
        elif provider == "azure":
            # Import Azure Blob Storage client
            try:
                from azure.storage.blob import BlobServiceClient
            except ImportError:
                raise HTTPException(
                    status_code=500,
                    detail="azure-storage-blob is not installed. Please install it to use Azure downloads."
                )
            
            if not all([account_name, account_key, container]):
                raise HTTPException(
                    status_code=400,
                    detail="Missing Azure credentials: account_name, account_key, and container are required"
                )
            
            try:
                # Create Azure Blob Service client
                connection_string = f"DefaultEndpointsProtocol=https;AccountName={account_name};AccountKey={account_key};EndpointSuffix=core.windows.net"
                blob_service_client = BlobServiceClient.from_connection_string(connection_string)
                container_client = blob_service_client.get_container_client(container)
                
                # List and download blobs
                blobs = container_client.list_blobs(name_starts_with=prefix or "")
                
                for blob in blobs:
                    # Skip directories
                    if blob.name.endswith('/'):
                        continue
                    
                    # Keep the blob's path below the prefix's folder.
                    filename = graph_docs.cloud_rel_path(blob.name, prefix)
                    if filename is None:
                        logger.warning(f"Skipped cloud object with an unsafe name: {blob.name}")
                        continue
                    local_path = graph_docs.kept_file_path(graphname, graph_docs.DOWNLOADS, filename)
                    os.makedirs(os.path.dirname(local_path), exist_ok=True)
                    
                    # Download blob
                    blob_client = container_client.get_blob_client(blob.name)
                    with open(local_path, "wb") as download_file:
                        download_file.write(blob_client.download_blob().readall())
                    
                    downloaded_files.append(filename)
                    logger.info(f"Downloaded {blob.name} to {local_path}")
                    
            except Exception as e:
                logger.error(f"Azure download error: {e}")
                raise HTTPException(status_code=500, detail=f"Azure error: {str(e)}")
        
        else:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported cloud provider: {provider}. Supported: s3, gcs, azure"
            )
        
        if not downloaded_files:
            return {
                "status": "warning",
                "message": "No files found in the specified cloud storage location",
                "graphname": graphname,
                "provider": provider,
                "downloaded_files": [],
            }
        
        logger.info(f"Downloaded {len(downloaded_files)} file(s) from {provider} for graph {graphname}")
        kept_conflicts = graph_docs.id_conflicts(graph_docs.list_kept_files(graphname))
        conflicts = {
            name: kept_conflicts[(graph_docs.DOWNLOADS, name)]
            for name in sorted(set(downloaded_files))
            if (graph_docs.DOWNLOADS, name) in kept_conflicts
        }
        
        return {
            "status": "success",
            "message": f"Successfully downloaded {len(downloaded_files)} file(s) from {provider}",
            "graphname": graphname,
            "provider": provider,
            "downloaded_files": downloaded_files,
            "conflicts": conflicts,
            "local_path": download_dir,
        }
    
    except HTTPException:
        raise
    except Exception as e:
        exc = traceback.format_exc()
        logger.error(f"Error downloading from cloud for graph {graphname}: {e}")
        logger.debug_pii(f"Cloud download error trace:\n{exc}")
        raise HTTPException(status_code=500, detail=f"Error downloading from cloud: {str(e)}")
    finally:
        await asyncio.to_thread(release_graph_lock, graphname, "download_from_cloud")


@router.get(route_prefix + "/{graphname}/cloud/list")
async def list_cloud_downloads(
    graphname: ValidGraphName,
    credentials: Annotated[HTTPBasicCredentials, Depends(ui_creds)],
):
    """
    List downloaded files from cloud storage for a specific graph.
    
    Parameters:
    - graphname: The graph name to list downloaded files for
    """
    await asyncio.to_thread(_require_document_admin, credentials, graphname)
    try:
        download_dir = graph_docs.source_dir(graphname, graph_docs.DOWNLOADS)
        
        if not os.path.exists(download_dir):
            return {
                "status": "success",
                "graphname": graphname,
                "files": [],
                "count": 0,
            }
        
        files = []
        # Downloads keep the object's path below the prefix, so walk subfolders.
        for filename in graph_docs.walk_files(download_dir):
            file_path = graph_docs.kept_file_path(graphname, graph_docs.DOWNLOADS, filename)
            if os.path.isfile(file_path):
                file_stat = os.stat(file_path)
                files.append({
                    "name": filename,
                    "size": file_stat.st_size,
                    "modified": file_stat.st_mtime,
                })
        
        return {
            "status": "success",
            "graphname": graphname,
            "files": files,
            "count": len(files),
        }
    
    except Exception as e:
        exc = traceback.format_exc()
        logger.error(f"Error listing cloud downloads for graph {graphname}: {e}")
        logger.debug_pii(f"List error trace:\n{exc}")
        raise HTTPException(status_code=500, detail=f"Error listing files: {str(e)}")


@router.delete(route_prefix + "/{graphname}/cloud/delete")
async def delete_cloud_downloads(
    graphname: ValidGraphName,
    credentials: Annotated[HTTPBasicCredentials, Depends(ui_creds)],
    filename: str = None,
):
    """
    Delete downloaded cloud files for a specific graph.
    
    Parameters:
    - graphname: The graph name whose downloaded files to clear
    - filename: If provided, only delete this specific file. Otherwise, delete all files.
    """
    await asyncio.to_thread(_require_document_admin, credentials, graphname)
    try:
        download_dir = graph_docs.source_dir(graphname, graph_docs.DOWNLOADS)
        
        if not os.path.exists(download_dir):
            return {
                "status": "success",
                "message": f"No downloaded files found for graph {graphname}",
                "deleted_files": [],
            }
        
        deleted_files = []
        
        if filename:
            # Delete corresponding JSONL file from temp folder FIRST
            temp_folder = graph_docs.converted_dir(graphname, graph_docs.DOWNLOADS)
            try:
                # The name may be a path in a subfolder; it must stay inside
                # the graph's folder.
                file_path = graph_docs.kept_file_path(graphname, graph_docs.DOWNLOADS, filename)
                jsonl_file = graph_docs.converted_path(graphname, graph_docs.DOWNLOADS, filename)
            except ValueError:
                raise HTTPException(status_code=400, detail=f"Invalid file name: {filename}")
            if os.path.exists(temp_folder):

                if os.path.exists(jsonl_file):
                    graph_docs.remove_file(jsonl_file, temp_folder)
                    logger.info(f"Deleted corresponding JSONL file: {os.path.basename(jsonl_file)}")
                    
                    # If temp folder is now empty, remove it
                    if not os.listdir(temp_folder):
                        os.rmdir(temp_folder)
                        logger.info(f"Removed empty temp folder for graph {graphname}")
            
            # Then delete the raw file, and the subfolders it leaves empty
            if os.path.exists(file_path) and os.path.isfile(file_path):
                graph_docs.remove_file(file_path, graph_docs.source_dir(graphname, graph_docs.DOWNLOADS))
                deleted_files.append(filename)
                logger.info(f"Deleted cloud download {filename} for graph {graphname}")
            else:
                raise HTTPException(status_code=404, detail=f"File {filename} not found")
        else:
            # Delete all files in the directory, subfolders included
            import shutil
            deleted_files = graph_docs.walk_files(download_dir)
            shutil.rmtree(download_dir, ignore_errors=True)
            
            # Also delete the entire temp folder for this graph
            temp_folder = graph_docs.converted_dir(graphname, graph_docs.DOWNLOADS)
            if os.path.exists(temp_folder):
                import shutil
                shutil.rmtree(temp_folder)
                logger.info(f"Deleted temp folder for graph {graphname}")
            
            logger.info(f"Deleted {len(deleted_files)} cloud download(s) for graph {graphname}")
        
        return {
            "status": "success",
            "message": f"Successfully deleted {len(deleted_files)} file(s)",
            "graphname": graphname,
            "deleted_files": deleted_files,
        }
    
    except HTTPException:
        raise
    except Exception as e:
        exc = traceback.format_exc()
        logger.error(f"Error deleting cloud downloads for graph {graphname}: {e}")
        logger.debug_pii(f"Delete error trace:\n{exc}")
        raise HTTPException(status_code=500, detail=f"Error deleting files: {str(e)}")


@router.post(f"{route_prefix}/config/llm")
async def save_llm_config(
    request: Request,
    credentials: Annotated[HTTPBasicCredentials, Depends(ui_creds)],
    llm_config_data: dict = Body(...)
):
    """
    Save LLM configuration and reload services.
    """
    try:
        graphname = llm_config_data.get("graphname")
        llm_access_mode = _resolve_llm_config_access(credentials, graphname)
        graphs = auth(credentials.username, credentials.password)[0]
        auth_header = _ecc_auth_header(credentials)
        if _ecc_jobs_running(graphs, auth_header):
            raise HTTPException(
                status_code=409,
                detail="ECC rebuild in progress. Please wait for it to complete before updating config."
            )
        if llm_config_lock.locked():
            raise HTTPException(
                status_code=409,
                detail="LLM config update already in progress. Please try again shortly."
            )
        async with llm_config_lock:
            # Save and reload in graphrag service
            from common.config import reload_llm_config

            if llm_access_mode == "chatbot_only":
                _check_graph_admin_chat_service(llm_config_data, graphname)
            candidate, graphname, scope = _prepare_llm_config(llm_config_data)

            if llm_access_mode == "chatbot_only" or (llm_access_mode == "full" and scope == "graph"):
                # Per-graph save: write only overrides to graph config file.
                # chatbot_only: can only set chat_service
                # full + scope=graph: can set completion_service, chat_service, multimodal_service
                from common.config import _config_file_lock

                if not graphname:
                    raise HTTPException(status_code=400, detail="graphname is required for per-graph config")

                graph_config_dir = f"configs/graph_configs/{graphname}"
                os.makedirs(graph_config_dir, exist_ok=True)
                graph_config_path = os.path.join(graph_config_dir, "server_config.json")

                with _config_file_lock:
                    if os.path.exists(graph_config_path):
                        with open(graph_config_path, "r") as f:
                            graph_server_config = json.load(f)
                    else:
                        graph_server_config = {}

                    graph_llm = graph_server_config.setdefault("llm_config", {})

                    if llm_access_mode == "chatbot_only":
                        # Graph admin: only chat_service
                        svc_keys = ["chat_service"]
                    else:
                        # Superadmin per-graph: all services
                        svc_keys = ["completion_service", "embedding_service", "chat_service", "multimodal_service"]

                    # Resolve both candidate and global to get fully expanded configs,
                    # then store only the delta as the graph override.
                    resolved_candidate = resolve_llm_services(candidate)
                    resolved_global = resolve_llm_services(llm_config)

                    for svc_key in svc_keys:
                        incoming = candidate.get(svc_key)
                        if incoming:
                            rc = resolved_candidate.get(svc_key, {})
                            rg = resolved_global.get(svc_key, {})
                            # Compute delta: keys whose resolved values differ
                            delta = {}
                            for k, v in rc.items():
                                if k == "authentication_configuration":
                                    continue
                                if rg.get(k) != v:
                                    delta[k] = v
                            if delta:
                                graph_llm[svc_key] = delta
                            else:
                                graph_llm.pop(svc_key, None)
                        else:
                            # Revert to inherit: remove override
                            graph_llm.pop(svc_key, None)

                    temp_file = f"{graph_config_path}.tmp"
                    with open(temp_file, "w") as f:
                        json.dump(graph_server_config, f, indent=2)
                    os.replace(temp_file, graph_config_path)

                result = {"status": "success"}
            else:
                # Superadmin global save
                result = reload_llm_config(candidate)

            if result["status"] != "success":
                raise HTTPException(status_code=500, detail=result["message"])
        
            return {
                "status": "success",
                "message": "Configuration saved successfully"
            }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error saving config: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post(f"{route_prefix}/config/llm/test")
async def test_llm_config(
    request: Request,
    credentials: Annotated[HTTPBasicCredentials, Depends(ui_creds)],
    llm_test_config: dict = Body(...)
):
    """
    Test LLM configuration by making actual API calls to the provider.
    Tests completion, embedding, and multimodal services.
    """
    test_results = {
        "completion": {"status": "not_tested", "message": ""},
        "chatbot": {"status": "not_tested", "message": ""},
        "embedding": {"status": "not_tested", "message": ""},
        "multimodal": {"status": "not_tested", "message": ""}
    }
    try:
        graphname = llm_test_config.get("graphname")
        llm_access_mode = _resolve_llm_config_access(credentials, graphname)

        # Build candidate config — same preparation as save
        if llm_access_mode == "chatbot_only":
            _check_graph_admin_chat_service(llm_test_config, graphname)
        candidate, graphname, scope = _prepare_llm_config(llm_test_config)
        # Resolve partial service configs into full configs for testing
        # (same resolution logic used when parsing config from disk)
        test_configs = resolve_llm_services(candidate)

        # Graph admins (chatbot_only) can only test chat_service
        if llm_access_mode == "chatbot_only":
            if "chat_service" in candidate:
                try:
                    test_config = test_configs["chat_service"]
                    model = test_config.get("llm_model", "")
                    llm_service = get_llm_service(test_config)
                    response = llm_service.llm.invoke("Say 'Connection successful' in 2 words")
                    if not response or not str(response).strip():
                        raise ValueError("LLM returned an empty response")
                    test_results["chatbot"]["status"] = "success"
                    test_results["chatbot"]["message"] = f"Chatbot LLM ({model}) connected successfully"
                except Exception as e:
                    test_results["chatbot"]["status"] = "error"
                    test_results["chatbot"]["message"] = f"Chatbot test failed: {str(e)}"
                    logger.error(f"Chatbot test failed for graph {graphname}: {str(e)}")

            chatbot_status = test_results["chatbot"]["status"]
            overall_status = "success" if chatbot_status == "success" else ("error" if chatbot_status == "error" else "not_tested")
            return {
                "status": overall_status,
                "message": "Connection test completed",
                "results": {"chatbot": test_results["chatbot"]}
            }

        # Full access: test all services from the resolved test configs

        # Test Completion Service
        if "completion_service" in test_configs:
            try:
                test_config = test_configs["completion_service"]
                model = test_config.get("llm_model", "")
                llm_service = get_llm_service(test_config)
                response = llm_service.llm.invoke("Say 'Connection successful' in 2 words")
                if not response or not str(response).strip():
                    raise ValueError("LLM returned an empty response")
                test_results["completion"]["status"] = "success"
                test_results["completion"]["message"] = f"Completion model ({model}) connected successfully"
            except Exception as e:
                test_results["completion"]["status"] = "error"
                test_results["completion"]["message"] = f"Completion test failed: {str(e)}"
                logger.error(f"Completion test failed: {str(e)}")

        # Test Chatbot Service (only if custom config provided in candidate;
        # when inheriting from completion, the completion test already covers it)
        if "chat_service" in candidate:
            try:
                test_config = test_configs["chat_service"]
                model = test_config.get("llm_model", "")
                llm_service = get_llm_service(test_config)
                response = llm_service.llm.invoke("Say 'Connection successful' in 2 words")
                if not response or not str(response).strip():
                    raise ValueError("LLM returned an empty response")
                test_results["chatbot"]["status"] = "success"
                test_results["chatbot"]["message"] = f"Chatbot LLM model ({model}) connected successfully"
            except Exception as e:
                test_results["chatbot"]["status"] = "error"
                test_results["chatbot"]["message"] = f"Chatbot test failed: {str(e)}"
                logger.error(f"Chatbot test failed: {str(e)}")

        # Test Embedding Service
        if "embedding_service" in test_configs:
            try:
                test_config = test_configs["embedding_service"]
                provider = test_config.get("embedding_model_service", "openai").lower()
                model = test_config.get("model_name", "")
                embedding_service_test = _create_embedding_service(provider, test_config)
                if not embedding_service_test:
                    raise ValueError(f"Provider '{provider}' not supported for embeddings")
                embeddings = embedding_service_test.embed_query("test connection")
                if not embeddings or len(embeddings) == 0:
                    raise ValueError("Embedding returned empty result")
                test_results["embedding"]["status"] = "success"
                test_results["embedding"]["message"] = f"Embedding model ({model}) connected successfully"
            except Exception as e:
                test_results["embedding"]["status"] = "error"
                test_results["embedding"]["message"] = f"Embedding test failed: {str(e)}"
                logger.error(f"Embedding test failed: {str(e)}")

        # Test Multimodal Service — verifies the model supports vision
        # When multimodal_service is absent (inheriting), use completion_service
        # config — that's what will be used at runtime after save.
        multimodal_config = test_configs.get("multimodal_service") or test_configs.get("completion_service")
        if multimodal_config:
            model = ""
            try:
                from langchain_core.messages import HumanMessage
                test_config = multimodal_config
                model = test_config.get("llm_model", "")
                llm_service = get_llm_service(test_config)
                # Send a small 20x20 red PNG to verify the model accepts image input.
                # Some providers (e.g. Bedrock) reject 1x1 images.
                TEST_IMAGE_B64 = (
                    "iVBORw0KGgoAAAANSUhEUgAAABQAAAAUCAIAAAAC64paAAAAKUlEQVR4"
                    "nGP8z0A+YKJAL8OoZhIBE6kakMGoZhIBE6kakMGoZhIBRZoBIpwBJy3"
                    "phGMAAAAASUVORK5CYII="
                )
                provider = test_config.get("llm_service", "").lower()
                # Google GenAI/VertexAI only accept image_url format;
                # Bedrock/Anthropic-native providers prefer type:"image" with source.
                if provider in ("genai", "vertexai"):
                    image_block = {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{TEST_IMAGE_B64}"},
                    }
                else:
                    image_block = {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/png",
                            "data": TEST_IMAGE_B64,
                        },
                    }
                vision_message = HumanMessage(
                    content=[
                        {"type": "text", "text": "Describe this image in one word."},
                        image_block,
                    ]
                )
                response = llm_service.llm.invoke([vision_message])
                if not response or not str(response).strip():
                    raise ValueError("Multimodal LLM returned an empty response")
                test_results["multimodal"]["status"] = "success"
                test_results["multimodal"]["message"] = f"Multimodal model ({model}) connected and supports vision"
            except Exception as e:
                test_results["multimodal"]["status"] = "error"
                test_results["multimodal"]["message"] = (
                    f"Multimodal test failed for model ({model}): {str(e)}. "
                    f"Please ensure the model supports vision input (e.g., GPT-4o, Claude 3.5+, Gemini)."
                )
                logger.error(f"Multimodal test failed: {str(e)}")

        # Determine overall status
        all_success = all(result["status"] == "success" for result in test_results.values() if result["status"] != "not_tested")
        any_error = any(result["status"] == "error" for result in test_results.values())

        overall_status = "success" if all_success and not any_error else "error" if any_error else "partial"

        return {
            "status": overall_status,
            "message": "Connection test completed",
            "results": test_results
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"LLM connection test failed: {str(e)}")
        return {
            "status": "error",
            "message": f"Test failed: {str(e)}",
            "results": test_results
        }


MASKED_SECRET = "********"


# Chat model settings that name a host its requests go to.
_CHAT_ENDPOINT_KEYS = ("base_url", "endpoint_url")
# Providers whose requests carry none of the server's API keys.
_KEYLESS_CHAT_SERVICES = {"ollama"}


def _brings_own_key(data: dict, incoming: dict) -> bool:
    """Whether the request carries its own API key: an authentication
    setting with no value kept from the saved configuration."""
    auths = [a for a in (data.get("authentication_configuration"),
                         incoming.get("authentication_configuration"))
             if isinstance(a, dict) and any(a.values())]
    return bool(auths) and not any(MASKED_SECRET in a.values() for a in auths)


def _check_graph_admin_chat_service(data: dict, graphname: str) -> None:
    """A graph admin chooses the chat model of their graph, on any host with
    their own API key. The server's saved API keys go only to the hosts they
    were saved for, and the prompt folder stays as a superuser set it.

    ``data`` is the request before its masked secrets are filled in."""
    incoming = data.get("chat_service")
    if not isinstance(incoming, dict):
        return
    current = get_chat_config(graphname) or {}
    service = str(incoming.get("llm_service") or current.get("llm_service") or "").lower()
    for key in _CHAT_ENDPOINT_KEYS:
        if (key in incoming and incoming[key] != current.get(key)
                and service not in _KEYLESS_CHAT_SERVICES
                and not _brings_own_key(data, incoming)):
            raise HTTPException(
                status_code=403,
                detail=f"Enter an API key to change '{key}' of the chat model.",
            )
    if "prompt_path" in incoming and incoming["prompt_path"] != current.get("prompt_path"):
        raise HTTPException(
            status_code=403,
            detail="Only a superuser can change 'prompt_path' of the chat model.",
        )
    current_auth = current.get("authentication_configuration") or {}
    for auth in (data.get("authentication_configuration"),
                 incoming.get("authentication_configuration")):
        if not isinstance(auth, dict) or MASKED_SECRET not in auth.values():
            continue
        changed = sorted(k for k, v in auth.items()
                         if v != MASKED_SECRET and current_auth.get(k) != v)
        if changed:
            raise HTTPException(
                status_code=403,
                detail=f"Enter the API key again to change {', '.join(changed)}.",
            )


def _prepare_llm_config(llm_config_data: dict):
    """
    Shared preparation for both save and test endpoints.

    1. Pop metadata keys (graphname, scope)
    2. Unmask MASKED_SECRET values using current config from disk
    3. Strip null service values (null = inherit, key should be absent)

    Returns (candidate_config, graphname, scope).
    The candidate_config is save-ready. Top-level parameters (authentication_configuration,
    region_name) are promoted from completion_service if missing and redundant per-service
    copies are stripped. reload_llm_config() and resolve_llm_services() handle injecting
    them back into service configs at runtime.
    """
    graphname = llm_config_data.pop("graphname", None)
    scope = llm_config_data.pop("scope", None)

    # Resolve masked secrets from disk before modifying the payload
    _unmask_auth(llm_config_data, graphname)

    # Strip null values — null means "inherit from base", key should be absent
    for key in list(llm_config_data.keys()):
        if llm_config_data[key] is None:
            del llm_config_data[key]

    # Normalize auth: ensure top-level authentication_configuration exists.
    # If missing, promote from completion_service so future config files
    # always have auth at the top level.
    if "authentication_configuration" not in llm_config_data:
        completion_svc = llm_config_data.get("completion_service")
        if isinstance(completion_svc, dict) and "authentication_configuration" in completion_svc:
            llm_config_data["authentication_configuration"] = completion_svc["authentication_configuration"]

    # Strip per-service auth if identical to top-level (redundant on disk;
    # reload_llm_config injects top-level auth into services on load)
    top_auth = llm_config_data.get("authentication_configuration")
    if top_auth:
        for svc_key in ["completion_service", "embedding_service", "multimodal_service", "chat_service"]:
            svc = llm_config_data.get(svc_key)
            if isinstance(svc, dict) and svc.get("authentication_configuration") == top_auth:
                del svc["authentication_configuration"]

    # Normalize region_name: promote from completion_service to top level,
    # strip per-service copies if identical (same pattern as auth).
    if "region_name" not in llm_config_data:
        completion_svc = llm_config_data.get("completion_service")
        if isinstance(completion_svc, dict) and "region_name" in completion_svc:
            llm_config_data["region_name"] = completion_svc["region_name"]

    top_region = llm_config_data.get("region_name")
    if top_region:
        for svc_key in ["completion_service", "embedding_service", "multimodal_service", "chat_service"]:
            svc = llm_config_data.get(svc_key)
            if isinstance(svc, dict) and svc.get("region_name") == top_region:
                del svc["region_name"]

    # Normalize prompt_path: promote from completion_service to top
    # level, strip per-service copies if identical (same pattern as
    # auth / region). The UI doesn't expose per-service prompt_paths;
    # in practice all services share the completion value.
    if "prompt_path" not in llm_config_data:
        completion_svc = llm_config_data.get("completion_service")
        if isinstance(completion_svc, dict) and "prompt_path" in completion_svc:
            llm_config_data["prompt_path"] = completion_svc["prompt_path"]

    top_prompt_path = llm_config_data.get("prompt_path")
    if top_prompt_path:
        # Embedding excluded — embedding services never use prompt_path.
        for svc_key in ["completion_service", "multimodal_service", "chat_service"]:
            svc = llm_config_data.get(svc_key)
            if isinstance(svc, dict) and svc.get("prompt_path") == top_prompt_path:
                del svc["prompt_path"]
        # If embedding_service somehow has a prompt_path on disk, strip
        # it — it's never read.
        emb = llm_config_data.get("embedding_service")
        if isinstance(emb, dict) and "prompt_path" in emb:
            del emb["prompt_path"]

    return llm_config_data, graphname, scope



def _mask_secret_values(auth_config: dict) -> dict:
    """Replace all values in an authentication_configuration dict with the masked sentinel."""
    return {k: MASKED_SECRET for k in auth_config}


def _unmask_auth(incoming: dict, graphname: str = None):
    """
    In-place: replace MASKED_SECRET values in incoming authentication_configuration
    with real values resolved through the full config chain via getters.

    Uses get_xxx_config(graphname) which resolves:
      Layer 1 (base) → Layer 2 (global service) → Layer 3 (graph base) → Layer 4 (graph service)
    """
    # Use completion_service as the primary source for top-level auth resolution
    # (backward compat: base bootstraps from completion_service)
    resolved_completion = get_completion_config(graphname)

    # Resolved configs for each service (lazy — only built if needed)
    _resolved_cache = {}
    def _get_resolved(svc_key):
        if svc_key not in _resolved_cache:
            getter = {
                "completion_service": get_completion_config,
                "embedding_service": get_embedding_config,
                "chat_service": get_chat_config,
                "multimodal_service": get_multimodal_config,
            }.get(svc_key)
            if getter:
                result = getter(graphname)
                _resolved_cache[svc_key] = result if result else {}
            else:
                _resolved_cache[svc_key] = {}
        return _resolved_cache[svc_key]

    def _resolve_real_value(key, svc_key=None):
        """Find real value for an auth key using the resolved config chain."""
        # Check the specific service first
        if svc_key:
            resolved = _get_resolved(svc_key)
            val = resolved.get("authentication_configuration", {}).get(key, "")
            if val and val != MASKED_SECRET:
                return val
        # Fallback to completion (which has full base resolution)
        val = resolved_completion.get("authentication_configuration", {}).get(key, "")
        if val and val != MASKED_SECRET:
            return val
        return ""

    # Top-level authentication_configuration
    if "authentication_configuration" in incoming:
        auth = incoming["authentication_configuration"]
        if isinstance(auth, dict):
            for k, v in auth.items():
                if v == MASKED_SECRET:
                    auth[k] = _resolve_real_value(k)

    # Per-service authentication_configuration
    for svc_key in ["completion_service", "embedding_service", "multimodal_service", "chat_service"]:
        svc = incoming.get(svc_key)
        if isinstance(svc, dict) and "authentication_configuration" in svc:
            auth = svc["authentication_configuration"]
            if isinstance(auth, dict):
                for k, v in auth.items():
                    if v == MASKED_SECRET:
                        auth[k] = _resolve_real_value(k, svc_key)


def _strip_auth(config: dict) -> dict:
    """Deep copy a config dict and mask all secret values in authentication_configuration sections."""
    result = copy.deepcopy(config)
    if "authentication_configuration" in result and isinstance(result["authentication_configuration"], dict):
        result["authentication_configuration"] = _mask_secret_values(result["authentication_configuration"])
    for service_key in ["completion_service", "embedding_service", "multimodal_service", "chat_service"]:
        svc = result.get(service_key)
        if svc and "authentication_configuration" in svc and isinstance(svc["authentication_configuration"], dict):
            svc["authentication_configuration"] = _mask_secret_values(svc["authentication_configuration"])
    return result


@router.get(f"{route_prefix}/chat_capabilities")
async def get_chat_capabilities(
    credentials: Annotated[HTTPBasicCredentials, Depends(ui_creds)],
    graphname: str | None = None,
):
    """Tool-calling / thinking capability of the resolved chat model.

    Lets the UI warn when the agentic engine is unavailable (the model can't
    tool-call) and disable the Agentic options in the chat menu.
    """
    from common.config import get_chat_config
    from common.llm_services.capabilities import model_capabilities

    caps = model_capabilities(get_chat_config(graphname))
    return {
        "supports_tool_calling": caps["supports_tool_calling"],
        "supports_thinking": caps["supports_thinking"],
        "agentic_available": caps["supports_tool_calling"],
    }


@router.get(f"{route_prefix}/config")
async def get_config(
    credentials: Annotated[HTTPBasicCredentials, Depends(ui_creds)],
    graphname: str | None = None,
    scope: str | None = None,
):
    """
    Get current server configuration to display in UI.
    Returns config WITHOUT any API keys or secrets.

    Query params:
        scope: "graph" to get per-graph overrides (superadmin only).
               Default (None or "global") returns global config.
    """
    try:
        llm_access_mode = _resolve_llm_config_access(credentials, graphname)
        safe_llm_config = _strip_auth(llm_config)

        if llm_access_mode == "chatbot_only":
            # Load graph-specific chat_service if it exists
            graph_chat_service = None
            if graphname:
                from common.config import _load_graph_llm_config
                graph_llm = _load_graph_llm_config(graphname)
                graph_chat_service = graph_llm.get("chat_service")
                if graph_chat_service:
                    graph_chat_service = copy.deepcopy(graph_chat_service)
                    if "authentication_configuration" in graph_chat_service and isinstance(graph_chat_service["authentication_configuration"], dict):
                        graph_chat_service["authentication_configuration"] = _mask_secret_values(graph_chat_service["authentication_configuration"])

            # Global chat info for "Inherited from" display
            global_chat = get_chat_config()
            global_chat_info = {
                "llm_service": global_chat.get("llm_service", ""),
                "llm_model": global_chat.get("llm_model", ""),
            }

            return {
                "llm_config": safe_llm_config,
                "llm_config_access": "chatbot_only",
                "chatbot_config": graph_chat_service,
                "global_chat_info": global_chat_info,
            }

        # Full access (superadmin/globaldesigner)
        if scope == "graph" and graphname:
            # Return per-graph overrides + global config for reference
            from common.config import _load_graph_config
            graph_cfg = _load_graph_config(graphname)
            graph_llm = graph_cfg.get("llm_config", {})
            # Mask auth in graph overrides
            safe_graph_overrides = {}
            for svc_key in ["completion_service", "chat_service", "embedding_service", "multimodal_service"]:
                svc_override = graph_llm.get(svc_key)
                if svc_override:
                    svc_copy = copy.deepcopy(svc_override)
                    if "authentication_configuration" in svc_copy and isinstance(svc_copy["authentication_configuration"], dict):
                        svc_copy["authentication_configuration"] = _mask_secret_values(svc_copy["authentication_configuration"])
                    safe_graph_overrides[svc_key] = svc_copy

            return {
                "llm_config": safe_llm_config,
                "graph_overrides": safe_graph_overrides,
                "graphrag_config": graphrag_config,
                "graphrag_overrides": graph_cfg.get("graphrag_config", {}),
                "use_cypher_default": use_cypher_default(),
                "llm_config_access": "full",
                "scope": "graph",
            }

        safe_db_config = copy.deepcopy(db_config)
        if safe_db_config.get("password"):
            safe_db_config["password"] = MASKED_SECRET
        if safe_db_config.get("apiToken"):
            safe_db_config["apiToken"] = MASKED_SECRET

        return {
            "llm_config": safe_llm_config,
            "db_config": safe_db_config,
            "graphrag_config": graphrag_config,
            "use_cypher_default": use_cypher_default(),
            "llm_config_access": "full",
            "scope": "global",
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error returning config: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to return config: {str(e)}")


@router.post(f"{route_prefix}/config/db/test")
async def test_db_connection(
    request: Request,
    credentials: Annotated[HTTPBasicCredentials, Depends(ui_creds)],
    db_test_config: dict = Body(...)
):
    """
    Test database connection with provided credentials from UI.

    Also probes vector-search capability (TigerGraph version and whether
    the ``gds.vector`` package is installed) so the operator knows
    upfront whether saving this configuration will yield a working
    vector store, not just a reachable database.
    """
    try:
        _require_roles(credentials, {"superuser"})
        # Substitute masked sentinel with stored values
        if db_test_config.get("password") == MASKED_SECRET:
            db_test_config["password"] = db_config.get("password", "")
        if db_test_config.get("apiToken") == MASKED_SECRET:
            db_test_config["apiToken"] = db_config.get("apiToken", "")
        test_conn = TigerGraphConnection(
            host=db_test_config["hostname"],
            username=db_test_config["username"],
            password=db_test_config["password"],
            gsPort=db_test_config["gsPort"],
            restppPort=db_test_config["restppPort"],
            graphname="",
        )

        # listGraphs() exercises the credentials; pyTigerGraph mints a
        # REST++ token on demand if the instance requires one.
        test_conn.listGraphs()

        # Vector capability probe — separate from the auth/reachability
        # check so version / GDS results report independently.
        # Hard requirement is TG version >= 4.2; the GDS package is
        # installed automatically by the embedding-store init on first
        # use if missing, so its absence is informational, not a
        # failure.
        tg_version = ""
        vector_supported = False
        vector_details = ""
        try:
            tg_version = str(test_conn.getVer())
            ver_parts = tg_version.split(".")
            major = int(ver_parts[0]) if ver_parts and ver_parts[0].isdigit() else 0
            minor = int(ver_parts[1]) if len(ver_parts) > 1 and ver_parts[1].isdigit() else 0
            if major < 4 or (major == 4 and minor < 2):
                vector_supported = False
                vector_details = (
                    f"TigerGraph {tg_version} does not support vector search "
                    "(4.2 or later required)."
                )
            else:
                vector_supported = True
                try:
                    sub_packages = test_conn.gsql("SHOW PACKAGE gds")
                except Exception:
                    sub_packages = ""
                if "- vector" in str(sub_packages):
                    vector_details = "GDS installed."
                else:
                    vector_details = (
                        "GDS will be installed automatically on first init "
                        "(may take a few minutes)."
                    )
        except Exception as vec_err:
            vector_details = f"Vector capability probe failed: {vec_err}"

        return {
            "status": "success",
            "message": "Connection successful",
            "tg_version": tg_version,
            "vector_supported": vector_supported,
            "vector_details": vector_details,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"DB connection test failed: {str(e)}")
        return {
            "status": "error",
            "message": f"Connection failed: {str(e)}"
        }


@router.post(f"{route_prefix}/config/db")
async def save_db_config(
    request: Request,
    credentials: Annotated[HTTPBasicCredentials, Depends(ui_creds)],
    db_config_data: dict = Body(...)
):
    """
    Save GraphDB configuration to server_config.json.
    """
    try:
        _require_roles(credentials, {"superuser"})
        graphs = auth(credentials.username, credentials.password)[0]
        auth_header = _ecc_auth_header(credentials)
        if _ecc_jobs_running(graphs, auth_header):
            raise HTTPException(
                status_code=409,
                detail="ECC rebuild in progress. Please wait for it to complete before updating config."
            )
        from common.config import reload_db_config
        # Substitute masked sentinel with stored values
        if db_config_data.get("password") == MASKED_SECRET:
            db_config_data["password"] = db_config.get("password", "")
        if db_config_data.get("apiToken") == MASKED_SECRET:
            db_config_data["apiToken"] = db_config.get("apiToken", "")

        result = reload_db_config(db_config_data)
        if result["status"] != "success":
            raise HTTPException(status_code=500, detail=result["message"])
        
        logger.info("GraphDB configuration saved successfully")
        
        return {
            "status": "success",
            "message": "GraphDB configuration saved successfully"
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error saving GraphDB config: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to save GraphDB config: {str(e)}")


# GraphRAG settings that name a service GraphRAG calls with each signed-in
# user's credentials.
_SERVICE_ADDRESS_KEYS = ("ecc", "chat_history_api")


def _check_service_addresses(roles, data: dict, current: dict, carry_over: bool) -> None:
    """Only a superuser changes the service addresses. For any other user, a
    value that differs from ``current`` is refused; with ``carry_over``, a
    missing value keeps the current one."""
    if "superuser" in (roles or []):
        return
    for key in _SERVICE_ADDRESS_KEYS:
        if key in data:
            if data[key] != current.get(key):
                raise HTTPException(
                    status_code=403,
                    detail=f"Only a superuser can change '{key}'.",
                )
        elif carry_over and key in current:
            data[key] = current[key]


@router.post(f"{route_prefix}/config/graphrag")
async def save_graphrag_config(
    request: Request,
    credentials: Annotated[HTTPBasicCredentials, Depends(ui_creds)],
    graphrag_config_data: dict = Body(...)
):
    """
    Save GraphRAG configuration.
    scope=graph saves per-graph overrides; default saves to global config.
    """
    try:
        roles = _require_roles(credentials, {"superuser", "globaldesigner"})
        graphs = auth(credentials.username, credentials.password)[0]
        auth_header = _ecc_auth_header(credentials)
        if _ecc_jobs_running(graphs, auth_header):
            raise HTTPException(
                status_code=409,
                detail="ECC rebuild in progress. Please wait for it to complete before updating config."
            )
        from common.config import SERVER_CONFIG, reload_graphrag_config, _config_file_lock

        scope = graphrag_config_data.pop("scope", None)
        graphname = graphrag_config_data.pop("graphname", None)

        if scope == "graph":
            if not graphname:
                raise HTTPException(status_code=400, detail="graphname is required for per-graph config")

            graph_config_dir = f"configs/graph_configs/{graphname}"
            os.makedirs(graph_config_dir, exist_ok=True)
            graph_config_path = os.path.join(graph_config_dir, "server_config.json")

            with _config_file_lock:
                if os.path.exists(graph_config_path):
                    with open(graph_config_path, "r") as f:
                        graph_server_config = json.load(f)
                else:
                    graph_server_config = {}

                with open(SERVER_CONFIG, "r") as f:
                    global_graphrag = json.load(f).get("graphrag_config") or {}
                _check_service_addresses(
                    roles, graphrag_config_data,
                    {**global_graphrag, **(graph_server_config.get("graphrag_config") or {})},
                    carry_over=False,
                )

                if graphrag_config_data:
                    graph_server_config["graphrag_config"] = graphrag_config_data
                else:
                    # Revert to inherit: remove overrides
                    graph_server_config.pop("graphrag_config", None)

                temp_file = f"{graph_config_path}.tmp"
                with open(temp_file, "w") as f:
                    json.dump(graph_server_config, f, indent=2)
                os.replace(temp_file, graph_config_path)

            return {
                "status": "success",
                "message": f"GraphRAG configuration saved for graph {graphname}"
            }
        else:
            # Global save
            with _config_file_lock:
                with open(SERVER_CONFIG, "r") as f:
                    server_config = json.load(f)

                _check_service_addresses(
                    roles, graphrag_config_data, server_config.get("graphrag_config") or {},
                    carry_over=True,
                )
                server_config["graphrag_config"] = graphrag_config_data

                temp_file = f"{SERVER_CONFIG}.tmp"
                with open(temp_file, "w") as f:
                    json.dump(server_config, f, indent=2)
                os.replace(temp_file, SERVER_CONFIG)

            # Reload from file (applies defaults for missing keys like chunker/extractor)
            result = reload_graphrag_config()
            if result["status"] != "success":
                raise HTTPException(status_code=500, detail=result["message"])

            return {
                "status": "success",
                "message": "GraphRAG configuration saved successfully"
            }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error saving GraphRAG config: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to save GraphRAG config: {str(e)}")


#: Per-prompt-type list of regex patterns that mark the start of the
#: placeholder-variables block. The first matching pattern wins.
#: Patterns are tried in order so the canonical Markdown headers
#: (``## Inputs`` / ``## Data``) match first; additional patterns
#: are kept as fallbacks for files saved under earlier formats.
_TEMPLATE_VAR_MARKERS = {
    "chatbot_response": [
        r'(?ms)^##\s*Inputs\b.*$',
        r'(?ms)^Question:\s*\{question\}.*$',
    ],
    "entity_relationship": [
        # No placeholders in the entity-relationship system prompt.
        # The whole content is editable.
    ],
    "community_summarization": [
        r'(?ms)^##\s*Data\b.*$',
        r'(?ms)^##\s*Inputs\b.*$',
        r'(?ms)^#######\s*-Data-.*$',
    ],
    "query_generation": [
        # ``{query_guidance}`` is a runtime-supplied partial — the user
        # must not be able to delete it from the editable body, so the
        # template-variables block starts at that placeholder line.
        r'(?m)^\{query_guidance\}\s*$',
        r'(?ms)^##\s*Inputs\b.*$',
        r'(?ms)^\{format_instructions\}.*$',
    ],
    "schema_extraction": [
        r'(?ms)^##\s*Inputs\b.*$',
    ],
}


def split_prompt_template(prompt_content: str, prompt_type: str) -> dict:
    """Split a prompt into editable prose and the trailing placeholder
    block that users should not modify.

    The placeholder block — everything from a canonical marker to end
    of file — is preserved verbatim so the saved file always renders
    with the original ``{placeholder}`` set even when the user's edit
    inadvertently removes them from the prose. POST ``/prompts``
    re-concatenates ``editable_content + "\\n\\n" + template_variables``
    on save.

    Returns ``{"editable_content": str, "template_variables": str}``.
    """
    for pattern in _TEMPLATE_VAR_MARKERS.get(prompt_type, []):
        match = re.search(pattern, prompt_content)
        if match:
            template_vars = prompt_content[match.start():].strip()
            editable = prompt_content[:match.start()].rstrip()
            return {
                "editable_content": editable,
                "template_variables": template_vars,
            }
    return {"editable_content": prompt_content, "template_variables": ""}


@router.get(f"{route_prefix}/prompts")
async def get_prompts(
    credentials: Annotated[HTTPBasicCredentials, Depends(ui_creds)],
    graphname: str | None = None,
):
    """
    Get all customizable prompts.
    Returns chatbot_response, entity_relationship, community_summarization, and query_generation prompts.
    """
    try:
        access_level = _require_prompt_access(credentials, graphname)
        chat_cfg = dict(get_chat_config(graphname))
        completion_cfg = dict(get_completion_config(graphname))
        if graphname:
            chat_cfg["graphname"] = graphname
            completion_cfg["graphname"] = graphname

        # ``chatbot_response`` and ``schema_extraction`` are consumed
        # by the chat agent and the schema-extraction LLM call, both of
        # which run through the chat service. Every other prompt is
        # consumed by completion-side code paths (entity / relationship
        # extraction, community summarization, schema mapping) and
        # resolves through the completion service's ``prompt_path``.
        # When no ``chat_service`` is configured, ``get_chat_config``
        # already falls back to ``completion_service`` so this routing
        # stays correct for single-service deployments.
        chat_llm = get_llm_service(chat_cfg)
        completion_llm = get_llm_service(completion_cfg)

        # Each entry: (LLM service, base_llm property name). The
        # property's resolution chain is graph-override →
        # ``prompt_path`` file → hardcoded default in base_llm.py, so
        # this single delegation gives the editor the right text in
        # every case.
        _PROMPT_SOURCE = {
            "chatbot_response":
                (chat_llm, "chatbot_response_prompt"),
            "entity_relationship":
                (completion_llm, "entity_relationship_extraction_prompt"),
            "community_summarization":
                (completion_llm, "community_summarize_prompt"),
            "query_generation":
                (completion_llm, "map_question_schema_prompt"),
            "schema_extraction":
                (chat_llm, "schema_extraction_prompt"),
            # Free-form partial injected into the four query-related
            # templates (map_question_to_schema, generate_function,
            # generate_cypher, generate_gsql). Empty by default.
            "query_guidance":
                (completion_llm, "query_guidance_prompt"),
            # Agentic (react) agent system prompt — runs through the chat service.
            "agentic_agent":
                (chat_llm, "agentic_agent_prompt"),
            # Deep Agent additional instructions — split, user portion only.
            "deep_agent":
                (chat_llm, None),
            # Agentic planner system prompt — runs through the chat service.
            "agentic_planner":
                (chat_llm, "agentic_planner_prompt"),
            # Front-desk triage / routing gate — runs through the chat service.
            "agentic_triage":
                (chat_llm, "agentic_triage_prompt"),
            # Classic datasource router (functions / vectorstore / history).
            "route_response":
                (chat_llm, "route_response_prompt"),
        }

        # Split prompts expose ONLY the user portion; the system prompt (rules
        # + runtime placeholders) is hardcoded in base_llm and never returned.
        _SPLIT_FILE = {
            "chatbot_response": "chatbot_response.txt",
            "entity_relationship": "entity_relationship_extraction.txt",
            "community_summarization": "community_summarization.txt",
            "schema_extraction": "schema_extraction.txt",
            "agentic_agent": "agentic_agent.txt",
            "deep_agent": "deep_agent.txt",
            "agentic_planner": "agentic_planner.txt",
            "agentic_triage": "agentic_triage.txt",
            "route_response": "route_response.txt",
        }

        def _get_prompt(prompt_type: str) -> dict:
            svc, prop = _PROMPT_SOURCE[prompt_type]
            if prompt_type in _SPLIT_FILE:
                try:
                    return {
                        "editable_content": svc.get_user_portion(
                            _SPLIT_FILE[prompt_type]
                        )
                    }
                except Exception as exc:
                    logger.warning(
                        f"Falling back to empty user portion for {prompt_type}: {exc}"
                    )
                    return {"editable_content": ""}
            # Non-split (query_generation, query_guidance): legacy full-template.
            try:
                text = getattr(svc, prop, "") or ""
            except Exception as exc:
                logger.warning(
                    f"Falling back to empty content for {prompt_type}: {exc}"
                )
                text = ""
            if not text:
                return {"editable_content": "", "template_variables": ""}
            return split_prompt_template(text, prompt_type)

        prompts = {pt: _get_prompt(pt) for pt in _PROMPT_SOURCE}

        default_prompt_path = chat_cfg.get(
            "prompt_path", "./common/prompts/openai_gpt4/"
        )
        if default_prompt_path.startswith("./"):
            default_prompt_path = default_prompt_path[2:]
        default_prompt_path = default_prompt_path.rstrip("/")

        # Graph-admin (chatbot_only) only sees chatbot_response
        if access_level == "chatbot_only":
            prompts = {"chatbot_response": prompts.get("chatbot_response", {"editable_content": ""})}

        return {
            "prompts": prompts,
            "prompt_path": default_prompt_path,
            "configured_provider": chat_cfg.get("llm_service", "openai"),
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching prompts: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to fetch prompts: {str(e)}")


@router.post(f"{route_prefix}/prompts")
async def save_prompts(
    credentials: Annotated[HTTPBasicCredentials, Depends(ui_creds)],
    prompt_data: dict = Body(...)
):
    """
    Save customized prompts.
    Expects: {
        "prompt_type": "chatbot_response|entity_relationship|community_summarization|query_generation|schema_extraction|query_guidance|route_response|agentic_agent|deep_agent|agentic_planner|agentic_triage",
        "editable_content": "...",
        "graphname": "..."  (optional - graph-admin users must supply this)
    }
    For split prompts ``editable_content`` is the user portion only; the system
    rules are hardcoded and never accepted here.
    """
    try:
        graphname = prompt_data.get("graphname")
        access_level = _require_prompt_access(credentials, graphname)
        prompt_type = prompt_data.get("prompt_type")

        # Graph-admin (chatbot_only) can only edit chatbot_response prompt
        if access_level == "chatbot_only" and prompt_type != "chatbot_response":
            raise HTTPException(status_code=403, detail="Graph admins can only edit the chatbot response prompt.")
        editable_content = prompt_data.get("editable_content")
        if editable_content is None:
            editable_content = prompt_data.get("content")

        if not prompt_type:
            raise HTTPException(status_code=400, detail="prompt_type is required")

        # ``template_variables`` is obsolete under the system/user split — the
        # saved file is the user portion only. An empty user portion is valid
        # for split prompts (reverts to the default, no additional instructions);
        # non-split prompts fail the required-placeholder check below.
        content = editable_content or ""

        if graphname:
            # Per-graph: only write the single customized prompt file to the override dir.
            # Non-customized prompts fall back to the global prompt_path at runtime.
            graph_prompt_dir = f"configs/graph_configs/{graphname}/prompts"
            os.makedirs(graph_prompt_dir, exist_ok=True)
            prompt_path = graph_prompt_dir
        else:
            # Global: route writes to the persistent override dir
            # ``configs/prompts/`` so user edits survive container
            # restarts. The dir starts empty — base_llm.py serves the
            # hardcoded default for every prompt the user hasn't
            # touched.
            #
            # ``prompt_path`` lives at the top level of ``llm_config``
            # and is injected into every service that doesn't override
            # it (mirrors the ``authentication_configuration`` /
            # ``region_name`` pattern). One write here suffices for
            # every consumer (chatbot_response via chat_service,
            # entity_relationship / schema_extraction via
            # completion_service, multimodal via multimodal_service).
            persistent_prompt_dir = "configs/prompts"
            os.makedirs(persistent_prompt_dir, exist_ok=True)
            new_path = f"./{persistent_prompt_dir}/"

            from common.config import reload_llm_config, _config_file_lock, SERVER_CONFIG
            # Acquire the lock to read-modify-write the server config,
            # then RELEASE before calling ``reload_llm_config()`` —
            # reload acquires the same lock internally, so calling it
            # while held would deadlock.
            changed = False
            with _config_file_lock:
                with open(SERVER_CONFIG, "r") as f:
                    server_cfg = json.load(f)
                llm_cfg = server_cfg.setdefault("llm_config", {})
                if (llm_cfg.get("prompt_path") or "").rstrip("/") != new_path.rstrip("/"):
                    llm_cfg["prompt_path"] = new_path
                    changed = True
                # Strip per-service copies — they're redundant once
                # the top-level field is set. Keeps the config clean
                # and avoids stale per-service entries shadowing the
                # global value. ``embedding_service`` is included
                # only to scrub stray entries; embedding models never
                # read prompt_path.
                for svc_key in (
                    "completion_service",
                    "chat_service",
                    "multimodal_service",
                    "embedding_service",
                ):
                    svc = llm_cfg.get(svc_key)
                    if isinstance(svc, dict) and "prompt_path" in svc:
                        del svc["prompt_path"]
                        changed = True
                if changed:
                    temp_file = f"{SERVER_CONFIG}.tmp"
                    with open(temp_file, "w") as f:
                        json.dump(server_cfg, f, indent=2)
                    os.replace(temp_file, SERVER_CONFIG)
            if changed:
                reload_llm_config()
            prompt_path = persistent_prompt_dir

        prompt_type_to_file = {
            "chatbot_response": "chatbot_response.txt",
            "entity_relationship": "entity_relationship_extraction.txt",
            "community_summarization": "community_summarization.txt",
            "query_generation": "map_question_to_schema.txt",
            "schema_extraction": "schema_extraction.txt",
            "query_guidance": "query_guidance.txt",
            "agentic_agent": "agentic_agent.txt",
            "deep_agent": "deep_agent.txt",
            "agentic_planner": "agentic_planner.txt",
            "agentic_triage": "agentic_triage.txt",
            "route_response": "route_response.txt",
        }

        if prompt_type not in prompt_type_to_file:
            raise HTTPException(status_code=400, detail=f"Invalid prompt_type: {prompt_type}")

        from common.utils.prompt_validation import (
            validate_and_escape_prompt,
            sanitize_user_portion,
            find_placeholders,
            SPLIT_PROMPT_TYPES,
        )

        # Hard length cap on user-portion prompts (split prompts + the
        # free-form Query Guidance partial). Runaway content can push the
        # surrounding hardcoded prompt past the LLM's context window. 8000
        # chars ≈ 2K tokens is plenty for instructions + a half-dozen examples.
        USER_PORTION_MAX_CHARS = 8000
        if (
            prompt_type in SPLIT_PROMPT_TYPES or prompt_type == "query_guidance"
        ) and len(content) > USER_PORTION_MAX_CHARS:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Prompt is too long ({len(content)} characters); "
                    f"keep it under {USER_PORTION_MAX_CHARS}."
                ),
            )

        removed_placeholders: list = []
        if prompt_type in SPLIT_PROMPT_TYPES:
            # Split prompt: the saved file is the user portion only. Detect any
            # placeholder-style ``{token}`` first (to report back to the user),
            # then strip them — the system prompt owns all runtime placeholders.
            removed_placeholders = find_placeholders(content)
            content = sanitize_user_portion(content)
        else:
            # Non-split (query_generation full template, query_guidance): escape
            # stray ``{token}`` occurrences and reject missing required placeholders.
            content, missing = validate_and_escape_prompt(content, prompt_type)
            if missing:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "Prompt is missing required placeholders: "
                        + ", ".join("{" + m + "}" for m in missing)
                        + ". Add them to the prompt before saving."
                    ),
                )

        file_path = os.path.join(prompt_path, prompt_type_to_file[prompt_type])
        # For a split prompt, an empty user portion means "revert to the shipped
        # default" — remove the override file so the built-in default user
        # portion is served, rather than persisting an empty file that would
        # shadow it.
        if prompt_type in SPLIT_PROMPT_TYPES and not content.strip():
            if os.path.exists(file_path):
                os.remove(file_path)
        else:
            temp_file = f"{file_path}.tmp"
            with open(temp_file, "w", encoding="utf-8") as f:
                f.write(content)
            os.replace(temp_file, file_path)

        messages = {
            "chatbot_response": "Chatbot response prompt saved successfully",
            "entity_relationship": "Entity relationship prompt saved successfully",
            "community_summarization": "Community summarization prompt saved successfully",
            "query_generation": "Question-to-schema mapping prompt saved successfully",
            "schema_extraction": "Schema extraction prompt saved successfully",
            "query_guidance": "Query guidance saved successfully",
            "agentic_agent": "React agent prompt saved successfully",
            "deep_agent": "Deep Agent instructions saved successfully",
            "agentic_planner": "Agentic planner prompt saved successfully",
            "agentic_triage": "Agent routing prompt saved successfully",
            "route_response": "Question routing prompt saved successfully",
        }
        resp = {"status": "success", "message": messages.get(prompt_type, "Prompt saved successfully")}
        # Heads-up (non-blocking) for split prompts: (1) which placeholder tokens
        # were removed, and (2) an LLM check for lines that try to override the
        # fixed system rules. The save still succeeds — the rules win at answer
        # time — so the UI can warn and offer the cleaned text.
        if prompt_type in SPLIT_PROMPT_TYPES:
            if removed_placeholders:
                resp["removed_placeholders"] = removed_placeholders
            if content.strip():
                try:
                    review_svc = get_llm_service(get_chat_config(graphname))
                    review = await asyncio.to_thread(
                        review_svc.review_user_portion_llm,
                        prompt_type_to_file[prompt_type],
                        content,
                    )
                    if review.get("has_conflict"):
                        resp["review"] = review
                except Exception as exc:
                    logger.warning(f"prompt conflict review failed: {exc}")
        return resp

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error saving prompt: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to save prompt: {str(e)}")