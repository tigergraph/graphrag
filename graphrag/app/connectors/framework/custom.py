"""Custom connectors: definitions a user adds to one graph from the UI.

A custom connector is the same JSON as a built-in one (``definitions/``),
read by the same REST adapter, router, schema install, references and
prompts. Its definition is kept per graph in ``data_sources.json`` under
``connector_definitions`` ({type: definition}), next to its sources.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..source_file import VERTEX_TYPES_KEY, load_document, replace_key
from .definition import ConnectorDefinition, builtin_types, load_builtin, parse

DEFINITIONS_KEY = "connector_definitions"
_RESERVED_KEYS = {DEFINITIONS_KEY, VERTEX_TYPES_KEY}
# Vertex types GraphRAG itself keeps on every graph.
_CORE_TYPES = {
    "document", "documentchunk", "content", "entity", "entitytype", "relationshiptype",
    "concept", "community", "resolvedentity", "image", "imagedescription",
}
_TEMPLATE_RE = re.compile(r"\{[^}]*\}")


class DefinitionError(ValueError):
    """A custom definition that cannot be used."""


def _path(config_root: str | Path, graphname: str) -> Path:
    return Path(config_root) / graphname / "data_sources.json"


def _raw(config_root: str | Path, graphname: str) -> dict[str, Any]:
    document = load_document(_path(config_root, graphname))
    stored = document.get(DEFINITIONS_KEY)
    return dict(stored) if isinstance(stored, dict) else {}


def custom_definitions(config_root: str | Path, graphname: str) -> list[ConnectorDefinition]:
    """The custom definitions saved on a graph that are still valid."""
    found = []
    for raw in _raw(config_root, graphname).values():
        try:
            found.append(ConnectorDefinition.model_validate(raw))
        except Exception:
            continue
    return sorted(found, key=lambda definition: definition.type)


def custom_definition(config_root: str | Path, graphname: str, connector_type: str) -> ConnectorDefinition | None:
    raw = _raw(config_root, graphname).get(connector_type)
    return ConnectorDefinition.model_validate(raw) if raw is not None else None


def validate(raw: Any, config_root: str | Path, graphname: str, replacing: str | None = None) -> ConnectorDefinition:
    """Parse a definition and check it can run next to the graph's other
    connectors. ``replacing`` is the type being edited, if any."""
    if not isinstance(raw, dict):
        raise DefinitionError("The definition must be a JSON object.")
    try:
        definition = parse(raw)
    except ValueError as exc:
        raise DefinitionError(str(exc)) from exc
    if replacing is not None and definition.type != replacing:
        raise DefinitionError(f"The type cannot change from {replacing!r} to {definition.type!r}.")
    builtins = {name: load_builtin(name) for name in builtin_types()}
    if definition.type in builtins:
        raise DefinitionError(f"{definition.type!r} is a built-in connector; choose another type.")
    if replacing is None and definition.type in _raw(config_root, graphname):
        raise DefinitionError(f"A connector called {definition.label!r} is already on this graph; choose another name.")
    if definition.adapter != "rest" or definition.api is None:
        raise DefinitionError('A custom connector uses the REST adapter: set "adapter": "rest" and an "api" section.')
    base = _TEMPLATE_RE.sub("x", definition.api.base_url)
    if not base.startswith("https://"):
        raise DefinitionError("api.base_url must start with https://.")
    others = list(builtins.values()) + [d for d in custom_definitions(config_root, graphname) if d.type != definition.type]
    if definition.file_key in _RESERVED_KEYS or any(d.file_key == definition.file_key for d in others):
        raise DefinitionError(f"file_key {definition.file_key!r} is already used; choose another.")
    if any(d.label.lower() == definition.label.lower() for d in others):
        raise DefinitionError(f"Another connector is already called {definition.label!r}.")
    for record in definition.records:
        if record.name.casefold() in _CORE_TYPES:
            raise DefinitionError(f"{record.name} is a GraphRAG type; choose another record type name.")
    owned = {
        record.name: d.type
        for d in others
        for record in d.records
        if record.role != "entity"
    }
    for record in definition.records:
        if record.role != "entity" and record.name in owned:
            raise DefinitionError(
                f"Record type {record.name} belongs to the {owned[record.name]} connector; "
                "name this connector's record types differently."
            )
    return definition


def save(config_root: str | Path, graphname: str, definition: ConnectorDefinition, raw: dict[str, Any]) -> None:
    """Keep the definition as the user wrote it (it was validated)."""
    stored = _raw(config_root, graphname)
    stored[definition.type] = raw
    replace_key(_path(config_root, graphname), DEFINITIONS_KEY, stored)


def delete(config_root: str | Path, graphname: str, connector_type: str) -> bool:
    stored = _raw(config_root, graphname)
    if stored.pop(connector_type, None) is None:
        return False
    replace_key(_path(config_root, graphname), DEFINITIONS_KEY, stored)
    return True
