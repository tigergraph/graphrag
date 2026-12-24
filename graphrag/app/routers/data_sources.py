"""Helpers shared by the data source routes in ``routers/connectors.py``:
access checks, the graph connection, and the state of a schema install."""

from __future__ import annotations

import threading
from typing import Any

from fastapi import HTTPException, Request
from fastapi.security import HTTPBasicCredentials

from common.config import validate_graphname
from common.utils.graph_locks import get_current_operation

_install_state: dict[str, dict[str, Any]] = {}
_install_state_lock = threading.Lock()


def _ui_basic_auth():
    from routers.ui import ui_basic_auth

    return ui_basic_auth


def _require_access(
    graphname: str,
    auth: tuple[list[str], HTTPBasicCredentials],
) -> HTTPBasicCredentials:
    validate_graphname(graphname)
    graphs, credentials = auth
    if graphname not in graphs:
        raise HTTPException(status_code=403, detail="Graph access is required.")
    from routers.ui import _require_roles

    _require_roles(credentials, {"superuser", "globaldesigner"})
    return credentials


def _connection(request: Request, graphname: str):
    authorization = request.headers.get("Authorization")
    if not authorization:
        raise HTTPException(status_code=401, detail="Missing Authorization header.")
    from routers.ui import ws_basic_auth

    _, conn = ws_basic_auth(authorization, graphname)
    return conn


def _set_install_state(graphname: str, **updates: Any) -> dict[str, Any]:
    with _install_state_lock:
        current = dict(_install_state.get(graphname) or {})
        current.update(updates)
        _install_state[graphname] = current
        return dict(current)


def _install_snapshot(graphname: str) -> dict[str, Any] | None:
    with _install_state_lock:
        state = _install_state.get(graphname)
        return dict(state) if state else None


def _visible_install(graphname: str, operation: str) -> dict[str, Any] | None:
    install = _install_snapshot(graphname)
    if get_current_operation(graphname) == operation and (
        not install or install.get("status") not in {"queued", "running"}
    ):
        install = {"status": "running", "operation": operation, **(install or {})}
    if not install or install.get("operation") != operation:
        return None
    return install


def _catalog_busy(exc: Exception) -> bool:
    text = str(exc).lower()
    return "lock catalog" in text or "another command is running" in text
