"""Data sources of every connector that has a definition, through one set of
routes: ``/ui/{graph}/data-sources/{type}/...``. Nothing here is specific to
a connector; what differs comes from ``connectors/definitions/<type>.json``
or, for a custom connector, the definition saved on the graph from the UI
(``connector_definitions`` in its data_sources.json)."""

from __future__ import annotations

import logging
import threading
import uuid
from datetime import datetime, timezone
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Body, Depends, HTTPException, Request
from fastapi.security import HTTPBasicCredentials

from common.utils.graph_locks import acquire_graph_lock, get_current_operation, release_graph_lock
from connectors.framework import custom as custom_definitions
from connectors.framework.builder import DraftError, build as build_definition
from connectors.framework import schema as framework_schema
from connectors.framework.check import check_records
from connectors.framework.definition import ConnectorDefinition, builtin_types, raw_builtin
from connectors.framework.engine import SyncEngine
from connectors.framework.filters import FilterError, Filters
from connectors.framework.graph_io import TigerGraphIO
from connectors.framework.http import ApiError, call_error
from connectors.framework.links import PendingLinks
from connectors.framework.references import (
    KnownValues,
    ReferenceIndex,
    ReferenceStore,
    ReferenceWriter,
    graph_definitions,
    graph_sources,
)
from connectors.framework.registry import adapter_for, definition_for, definitions
from connectors.framework.shared_types import view as shared_types_view
from connectors.framework.source import DataSource
from connectors.framework.store import MASKED_SECRET, SourceStore
from routers.data_sources import (
    _catalog_busy,
    _connection,
    _install_snapshot,
    _require_access,
    _set_install_state,
    _ui_basic_auth,
    _visible_install,
)

logger = logging.getLogger(__name__)
router = APIRouter(tags=["Data Sources"])
route_prefix = "/ui"

Auth = Annotated[tuple[list[str], HTTPBasicCredentials], Depends(_ui_basic_auth())]

# Secrets of connectors that do not save them: kept in memory until restart.
_secrets: dict[tuple[str, str, str], dict[str, str]] = {}
_secrets_lock = threading.Lock()
_runs: dict[str, dict[str, Any]] = {}
_runs_lock = threading.Lock()


_CONFIG_ROOT = "configs/graph_configs"


def _definition(graphname: str, connector_type: str) -> ConnectorDefinition:
    """A built-in definition, or a custom one saved on this graph."""
    if connector_type in builtin_types():
        return definition_for(connector_type)
    try:
        found = custom_definitions.custom_definition(_CONFIG_ROOT, graphname, connector_type)
    except Exception as exc:
        raise HTTPException(status_code=409, detail=f"The saved '{connector_type}' definition is not valid: {exc}")
    if found is None:
        raise HTTPException(status_code=404, detail=f"Unknown connector type '{connector_type}'.")
    return found


def _store(definition: ConnectorDefinition) -> SourceStore:
    return SourceStore(definition)


def _source(graphname: str, definition: ConnectorDefinition, source_id: str) -> DataSource:
    try:
        return _store(definition).get(graphname, source_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Data source not found.")


def _with_secrets(graphname: str, definition: ConnectorDefinition, source: DataSource) -> DataSource:
    """The source with its secrets, from the file or from memory."""
    with _secrets_lock:
        remembered = dict(_secrets.get((graphname, definition.type, source.id)) or {})
    resolved = source.model_copy(deep=True)
    for name in definition.secret_fields():
        value = remembered.get(name) or resolved.connection.get(name) or ""
        if not value:
            raise HTTPException(
                status_code=409,
                detail=f"The {definition.label} {name.replace('_', ' ')} is not available. Test the connection again and enter it.",
            )
        resolved.connection[name] = value
    return resolved


def _view(graphname: str, definition: ConnectorDefinition, source: DataSource | dict) -> dict:
    payload = _store(definition).redact(source) if isinstance(source, DataSource) else dict(source)
    with _secrets_lock:
        remembered = _secrets.get((graphname, definition.type, payload.get("id"))) or {}
    stored = payload.get("connection") or {}
    payload["token_available"] = all(
        remembered.get(name) or stored.get(name) for name in definition.secret_fields()
    )
    for name in definition.secret_fields():
        payload["connection"][name] = MASKED_SECRET if payload["token_available"] else ""
    payload["sync_running"] = get_current_operation(graphname) == f"{definition.type}_sync:{payload.get('id')}"
    return payload


def _pending(graphname: str, definition: ConnectorDefinition) -> PendingLinks:
    return PendingLinks.for_graph(_store(definition).config_root, graphname)


def _references(graphname: str, definition: ConnectorDefinition) -> ReferenceStore:
    return ReferenceStore.for_graph(_store(definition).config_root, graphname)


def _others(graphname: str, definition: ConnectorDefinition) -> list[ConnectorDefinition]:
    """Every definition known on the graph (built-in and custom)."""
    return graph_definitions(_store(definition).config_root, graphname)


def _resolve_references(conn, graphname: str, definition: ConnectorDefinition) -> int:
    """Write the graph's waiting references that can be written now (after
    a schema install added the types or pairs they need)."""
    root = _store(definition).config_root
    store = ReferenceStore.for_graph(root, graphname)
    graph = TigerGraphIO(conn)
    writer = ReferenceWriter(
        graph,
        ReferenceIndex(graph_definitions(root, graphname)),
        KnownValues(graph, graph_sources(root, graphname), store.choices()),
        store,
    )
    written = writer.resolve_waiting(graph.existing)
    store.save()
    return written


def _call_error(definition: ConnectorDefinition, exc: ApiError) -> HTTPException:
    error = call_error(exc, definition.label, definition.errors)
    return HTTPException(status_code=400 if 400 <= error.status_code < 500 else 502, detail=error.detail)


def _parse_source(definition: ConnectorDefinition, source_id: str, payload: dict) -> DataSource:
    data = dict(payload or {})
    data.setdefault("id", source_id)
    data["type"] = definition.type
    if data["id"] != source_id:
        raise HTTPException(status_code=400, detail="Path source id must match the request body.")
    try:
        return DataSource.model_validate(data)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get(f"{route_prefix}/{{graphname}}/connector-types")
def list_connector_types(graphname: str, auth: Auth):
    """The definitions the UI builds its cards from (no API details)."""
    _require_access(graphname, auth)
    views = [_type_view(definition) for definition in definitions()]
    views += [{**_type_view(definition), "custom": True} for definition in custom_definitions.custom_definitions(_CONFIG_ROOT, graphname)]
    return {"types": views, "shared_types": shared_types_view()}


# -- custom connectors ---------------------------------------------------------


@router.get(f"{route_prefix}/{{graphname}}/connector-definitions/examples/{{connector_type}}")
def example_definition(graphname: str, connector_type: str, auth: Auth):
    """A built-in definition, as a starting point for a custom one."""
    _require_access(graphname, auth)
    if connector_type not in builtin_types():
        raise HTTPException(status_code=404, detail=f"Unknown connector type '{connector_type}'.")
    return raw_builtin(connector_type)


def _summary(definition: ConnectorDefinition) -> dict:
    return {
        "type": definition.type,
        "label": definition.label,
        "records": [{"name": record.name, "role": record.role} for record in definition.records],
        "edges": sorted({edge.name for edge in definition.edges}),
        "connection": [field.name for field in definition.connection],
        "filters": [spec.name for spec in definition.filters],
        "prompts": definition.prompts is not None,
        "recognized": [record.name for record in definition.records if record.recognized_by is not None],
    }


@router.post(f"{route_prefix}/{{graphname}}/connector-definitions/validate")
def validate_definition(graphname: str, auth: Auth, payload: dict = Body(...)):
    """Check a custom definition without saving it."""
    _require_access(graphname, auth)
    try:
        definition = custom_definitions.validate(payload.get("definition"), _CONFIG_ROOT, graphname, payload.get("replacing"))
    except custom_definitions.DefinitionError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "summary": _summary(definition)}


@router.post(f"{route_prefix}/{{graphname}}/connector-definitions/preview")
def preview_definition(graphname: str, request: Request, auth: Auth, payload: dict = Body(...)):
    """The schema an unsaved connector would add to this graph, from the
    form (``draft``) or from JSON (``definition``). Saves nothing."""
    _require_access(graphname, auth)
    try:
        raw = build_definition(payload["draft"]) if payload.get("draft") is not None else payload.get("definition")
        definition = custom_definitions.validate(raw, _CONFIG_ROOT, graphname, payload.get("replacing"))
    except (DraftError, custom_definitions.DefinitionError) as exc:
        return {"ok": False, "error": str(exc)}
    status = framework_schema.status(_connection(request, graphname), definition, _others(graphname, definition))
    return {
        "ok": True,
        "definition": raw,
        "summary": _summary(definition),
        "schema": {name: status.get(name) for name in ("status", "conflicts", "preview")},
    }


@router.get(f"{route_prefix}/{{graphname}}/connector-definitions/{{connector_type}}")
def get_definition(graphname: str, connector_type: str, auth: Auth):
    _require_access(graphname, auth)
    raw = custom_definitions._raw(_CONFIG_ROOT, graphname).get(connector_type)
    if raw is None:
        raise HTTPException(status_code=404, detail=f"No custom connector '{connector_type}' on this graph.")
    return raw


@router.put(f"{route_prefix}/{{graphname}}/connector-definitions/{{connector_type}}")
def save_definition(graphname: str, connector_type: str, auth: Auth, payload: dict = Body(...)):
    """Add a custom connector to this graph, or change its definition."""
    _require_access(graphname, auth)
    existing = custom_definitions._raw(_CONFIG_ROOT, graphname)
    replacing = connector_type if connector_type in existing else None
    try:
        definition = custom_definitions.validate(payload, _CONFIG_ROOT, graphname, replacing)
    except custom_definitions.DefinitionError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if definition.type != connector_type:
        raise HTTPException(status_code=400, detail="The path type must match the definition's type.")
    custom_definitions.save(_CONFIG_ROOT, graphname, definition, payload)
    return {"summary": _summary(definition)}


@router.delete(f"{route_prefix}/{{graphname}}/connector-definitions/{{connector_type}}")
def delete_definition(graphname: str, connector_type: str, auth: Auth):
    """Remove a custom connector that has no sources. Its schema and data
    stay on the graph."""
    _require_access(graphname, auth)
    definition = _definition(graphname, connector_type)
    if connector_type in builtin_types():
        raise HTTPException(status_code=400, detail="A built-in connector cannot be removed.")
    if _store(definition).load(graphname):
        raise HTTPException(status_code=409, detail=f"Delete the {definition.label} sources first.")
    custom_definitions.delete(_CONFIG_ROOT, graphname, connector_type)
    return {"status": "deleted"}


def _type_view(definition: ConnectorDefinition) -> dict:
    view = definition.model_dump(mode="json", include={"type", "label", "connection", "filters", "records", "ui", "store_secrets"})
    loadable = set(definition.api.choices) if definition.api is not None else set()
    for flt in view["filters"]:
        flt["load_choices"] = flt["name"] in loadable
    return view


@router.get(f"{route_prefix}/{{graphname}}/data-sources/{{connector_type}}")
def list_sources(graphname: str, connector_type: str, auth: Auth):
    _require_access(graphname, auth)
    definition = _definition(graphname, connector_type)
    return {"sources": [_view(graphname, definition, source) for source in _store(definition).load(graphname)]}


@router.put(f"{route_prefix}/{{graphname}}/data-sources/{{connector_type}}/{{source_id}}")
def save_source(graphname: str, connector_type: str, source_id: str, auth: Auth, payload: dict = Body(...)):
    _require_access(graphname, auth)
    definition = _definition(graphname, connector_type)
    source = _parse_source(definition, source_id, payload)
    _remember(graphname, definition, source)
    try:
        saved = _store(definition).upsert(graphname, source)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"source": _view(graphname, definition, saved)}


@router.delete(f"{route_prefix}/{{graphname}}/data-sources/{{connector_type}}/{{source_id}}")
def delete_source(graphname: str, connector_type: str, source_id: str, auth: Auth):
    _require_access(graphname, auth)
    definition = _definition(graphname, connector_type)
    try:
        _store(definition).delete(graphname, source_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Data source not found.")
    with _secrets_lock:
        _secrets.pop((graphname, definition.type, source_id), None)
    pending = _pending(graphname, definition)
    if pending.drop(f"{definition.type}/{source_id}"):
        pending.save()
    references = _references(graphname, definition)
    if references.drop_owner(f"{definition.type}/{source_id}"):
        references.save()
    return {"status": "deleted"}


def _remember(graphname: str, definition: ConnectorDefinition, source: DataSource) -> None:
    """Keep entered secrets in memory for a connector that does not save them."""
    entered = {
        name: str(source.connection.get(name) or "").strip()
        for name in definition.secret_fields()
        if str(source.connection.get(name) or "").strip() not in ("", MASKED_SECRET)
    }
    if entered:
        with _secrets_lock:
            _secrets.setdefault((graphname, definition.type, source.id), {}).update(entered)


@router.post(f"{route_prefix}/{{graphname}}/data-sources/{{connector_type}}/{{source_id}}/test")
def test_source(graphname: str, connector_type: str, source_id: str, auth: Auth, payload: dict = Body(...)):
    """Test the entered connection, then save the source."""
    _require_access(graphname, auth)
    definition = _definition(graphname, connector_type)
    candidate = _parse_source(definition, source_id, payload)
    _remember(graphname, definition, candidate)
    store = _store(definition)
    try:
        saved = store.upsert(graphname, candidate)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    resolved = _with_secrets(graphname, definition, saved)
    adapter = adapter_for(definition, resolved)
    try:
        tested = adapter.test_connection()
    except ApiError as exc:
        raise _call_error(definition, exc)
    finally:
        adapter.close()
    saved.sync.last_tested_at = datetime.now(timezone.utc)
    if saved.sync.last_error and "is not available" in saved.sync.last_error:
        saved.sync.last_error = None
    store.update_runtime_state(graphname, saved)
    return {
        "status": "connected",
        "account": tested.get("account"),
        "link_error": tested.get("link_error"),
        "tested_at": saved.sync.last_tested_at.isoformat(),
        "source": _view(graphname, definition, saved),
    }


@router.get(f"{route_prefix}/{{graphname}}/data-sources/{{connector_type}}/{{source_id}}/choices/{{filter_name}}")
def filter_choices(graphname: str, connector_type: str, source_id: str, filter_name: str, auth: Auth):
    _require_access(graphname, auth)
    definition = _definition(graphname, connector_type)
    source = _with_secrets(graphname, definition, _source(graphname, definition, source_id))
    adapter = adapter_for(definition, source)
    try:
        found = adapter.choices(filter_name)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"The {filter_name} filter has no choices to load.")
    except ApiError as exc:
        raise _call_error(definition, exc)
    finally:
        adapter.close()
    # Kept per graph: the values a recognizer accepts (every project this
    # account can read, not only the ingested ones).
    references = _references(graphname, definition)
    references.set_choices(
        f"{definition.type}/{source_id}/{filter_name}", [str(choice.get("value")) for choice in found if choice.get("value")]
    )
    references.save()
    return {"choices": found}


@router.post(f"{route_prefix}/{{graphname}}/data-sources/{{connector_type}}/{{source_id}}/count")
def preview_count(graphname: str, connector_type: str, source_id: str, auth: Auth, scope: dict = Body(...)):
    """How many records the given filters select, before saving them."""
    _require_access(graphname, auth)
    definition = _definition(graphname, connector_type)
    source = _with_secrets(graphname, definition, _source(graphname, definition, source_id))
    if source.sync.last_tested_at is None:
        raise HTTPException(status_code=409, detail=f"Test this {definition.label} connection before previewing.")
    try:
        filters = Filters(definition, scope)
    except FilterError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    adapter = adapter_for(definition, source)
    try:
        count = adapter.count(filters.pushdown())
    except ApiError as exc:
        raise _call_error(definition, exc)
    finally:
        adapter.close()
    return {"count": count}


@router.post(f"{route_prefix}/{{graphname}}/data-sources/{{connector_type}}/{{source_id}}/check")
def check_source(graphname: str, connector_type: str, source_id: str, auth: Auth):
    """Read a few records with the saved source and show what an ingest
    would store for them. Nothing is written, so it works before the schema
    is installed."""
    _require_access(graphname, auth)
    definition = _definition(graphname, connector_type)
    source = _with_secrets(graphname, definition, _source(graphname, definition, source_id))
    adapter = adapter_for(definition, source)
    try:
        return check_records(definition, adapter, source.scope)
    except ApiError as exc:
        raise _call_error(definition, exc)
    except (FilterError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    finally:
        adapter.close()


def _schema_status(conn, graphname: str, definition: ConnectorDefinition) -> dict:
    operation = f"install_{definition.type}_schema"
    try:
        status = framework_schema.status(conn, definition, _others(graphname, definition))
    except Exception as exc:
        install = _visible_install(graphname, operation)
        if install and install.get("status") in {"queued", "running"} and _catalog_busy(exc):
            return {"status": "incomplete", "missing": {}, "conflicts": [], "install": install}
        raise
    status["install"] = _visible_install(graphname, operation)
    return status


@router.get(f"{route_prefix}/{{graphname}}/data-sources/{{connector_type}}/schema")
def schema_status(graphname: str, connector_type: str, request: Request, auth: Auth):
    _require_access(graphname, auth)
    definition = _definition(graphname, connector_type)
    return _schema_status(_connection(request, graphname), graphname, definition)


@router.post(f"{route_prefix}/{{graphname}}/data-sources/{{connector_type}}/schema/install")
def install_schema(graphname: str, connector_type: str, request: Request, auth: Auth):
    _require_access(graphname, auth)
    definition = _definition(graphname, connector_type)
    sources = _store(definition).load(graphname)
    if not sources:
        raise HTTPException(status_code=409, detail=f"Save a {definition.label} connection before installing its schema.")
    if not any(source.sync.last_tested_at for source in sources):
        raise HTTPException(status_code=409, detail=f"Test a {definition.label} connection before installing its schema.")
    authorization = request.headers.get("Authorization")
    if not authorization:
        raise HTTPException(status_code=401, detail="Missing Authorization header.")
    operation = f"install_{definition.type}_schema"
    if not acquire_graph_lock(graphname, operation):
        current = get_current_operation(graphname) or "another operation"
        if current == operation:
            return {"status": "submitted", "install": _install_snapshot(graphname) or {"status": "running"}}
        raise HTTPException(status_code=409, detail=f"Graph '{graphname}' is busy with '{current}'.")
    install = _set_install_state(
        graphname,
        operation=operation,
        status="queued",
        started_at=datetime.now(timezone.utc).isoformat(),
        completed_at=None,
        error=None,
    )

    def run() -> None:
        error: Exception | None = None
        try:
            _set_install_state(graphname, status="running")
            from routers.ui import ws_basic_auth

            _, conn = ws_basic_auth(authorization, graphname)
            others = _others(graphname, definition)
            before = framework_schema.status(conn, definition, others)
            if before["status"] == "not_initialized":
                raise RuntimeError(f"Initialize the knowledge graph before installing the {definition.label} connector schema.")
            if before["status"] == "conflict":
                conflicts = "; ".join(before.get("conflicts") or [])
                raise RuntimeError(f"Existing graph schema conflicts with the {definition.label} schema." + (f" {conflicts}" if conflicts else ""))
            if before["status"] != "installed":
                result = framework_schema.install(conn, graphname, definition, others)
                if result.get("status") == "error":
                    raise RuntimeError(result.get("error") or f"{definition.label} schema installation failed.")
                retrievers = result.get("retrievers") or {}
                if retrievers.get("status") == "error":
                    raise RuntimeError(f"The schema was applied, but retriever installation failed: {retrievers.get('error', 'unknown error')}")
            _, check_conn = ws_basic_auth(authorization, graphname)
            after = framework_schema.status(check_conn, definition, others)
            if after["status"] != "installed":
                missing = after.get("missing") or {}
                conflicts = "; ".join(after.get("conflicts") or [])
                raise RuntimeError(
                    f"{definition.label} schema installation completed, but verification did not find a compatible schema."
                    + (f" Missing: {missing}." if missing else "")
                    + (f" Conflicts: {conflicts}." if conflicts else "")
                )
            try:
                # Links that waited for this connector's types can be written now.
                _resolve_references(check_conn, graphname, definition)
            except Exception:
                logger.warning("writing waiting references after the %s install failed", definition.label, exc_info=True)
        except Exception as exc:
            error = exc
            logger.exception("%s schema installation failed graph=%s", definition.label, graphname)
        finally:
            release_graph_lock(graphname, operation)
        _set_install_state(
            graphname,
            status="failed" if error else "completed",
            completed_at=datetime.now(timezone.utc).isoformat(),
            error=str(error)[:1000] if error else None,
        )

    try:
        threading.Thread(target=run, name=f"{definition.type}-schema-install-{graphname}", daemon=True).start()
    except Exception:
        release_graph_lock(graphname, operation)
        raise
    return {"status": "submitted", "install": install}


def _set_run(run_id: str, /, **updates: Any) -> None:
    with _runs_lock:
        current = dict(_runs.get(run_id) or {})
        current.update(updates)
        _runs[run_id] = current


@router.post(f"{route_prefix}/{{graphname}}/data-sources/{{connector_type}}/{{source_id}}/sync")
def start_sync(graphname: str, connector_type: str, source_id: str, request: Request, background_tasks: BackgroundTasks, auth: Auth):
    _require_access(graphname, auth)
    definition = _definition(graphname, connector_type)
    source = _with_secrets(graphname, definition, _source(graphname, definition, source_id))
    if not source.enabled:
        raise HTTPException(status_code=409, detail=f"This {definition.label} data source is disabled.")
    if source.sync.last_tested_at is None:
        raise HTTPException(status_code=409, detail=f"Test this {definition.label} connection before synchronization.")
    authorization = request.headers.get("Authorization")
    if not authorization:
        raise HTTPException(status_code=401, detail="Missing Authorization header.")
    conn = _connection(request, graphname)
    if framework_schema.status(conn, definition, _others(graphname, definition))["status"] != "installed":
        raise HTTPException(
            status_code=409,
            detail=f"The {definition.label} schema is not installed for this graph. Install it from Data Sources before synchronization.",
        )
    operation = f"{definition.type}_sync:{source_id}"
    if not acquire_graph_lock(graphname, operation):
        current = get_current_operation(graphname) or "another operation"
        raise HTTPException(status_code=409, detail=f"Graph '{graphname}' is busy with '{current}'.")
    run_id = uuid.uuid4().hex
    try:
        _set_run(run_id, run_id=run_id, graphname=graphname, connector_type=definition.type, source_id=source_id,
                 status="queued", started_at=datetime.now(timezone.utc).isoformat())
    except Exception:
        release_graph_lock(graphname, operation)
        raise

    def run() -> None:
        result: dict[str, Any] | None = None
        error: Exception | None = None
        try:
            _set_run(run_id, status="running")
            from routers.ui import ws_basic_auth

            _, fresh_conn = ws_basic_auth(authorization, graphname)
            fresh = _with_secrets(graphname, definition, _source(graphname, definition, source_id))
            engine = SyncEngine(
                graphname,
                fresh,
                definition,
                adapter_for(definition, fresh, graphname),
                TigerGraphIO(fresh_conn),
                _store(definition),
                schema_status=lambda: framework_schema.status(fresh_conn, definition, _others(graphname, definition)),
            )
            result = engine.run()
        except Exception as exc:
            error = exc
            logger.exception("%s sync failed graph=%s source=%s", definition.label, graphname, source_id)
        finally:
            release_graph_lock(graphname, operation)
        _set_run(
            run_id,
            status="failed" if error else "completed",
            completed_at=datetime.now(timezone.utc).isoformat(),
            **({"error": str(error)[:1000]} if error else {"result": result}),
        )

    try:
        background_tasks.add_task(run)
    except Exception:
        release_graph_lock(graphname, operation)
        raise
    return {"status": "submitted", "run_id": run_id}


@router.get(f"{route_prefix}/{{graphname}}/data-sources/{{connector_type}}/{{source_id}}/sync/{{run_id}}")
def sync_status(graphname: str, connector_type: str, source_id: str, run_id: str, auth: Auth):
    _require_access(graphname, auth)
    with _runs_lock:
        state = dict(_runs.get(run_id) or {})
    if not state or state.get("graphname") != graphname or state.get("source_id") != source_id or state.get("connector_type") != connector_type:
        raise HTTPException(status_code=404, detail="Sync run not found.")
    return state
