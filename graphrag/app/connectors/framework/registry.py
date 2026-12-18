"""Definitions and adapters by connector type."""

from __future__ import annotations

from .definition import ConnectorDefinition, builtin_types, load_builtin
from .rest_adapter import RestAdapter
from .source import DataSource


def definitions() -> list[ConnectorDefinition]:
    return [load_builtin(name) for name in builtin_types()]


def definition_for(connector_type: str, source: DataSource | None = None) -> ConnectorDefinition:
    """A built-in definition, or the one a custom source carries."""
    if source is not None and source.definition is not None:
        return ConnectorDefinition.model_validate(source.definition)
    return load_builtin(connector_type)


def adapter_for(definition: ConnectorDefinition, source: DataSource, graphname: str | None = None) -> RestAdapter:
    from .chunking import chunker_for

    return RestAdapter(definition, source, chunk=chunker_for(graphname) if graphname else None)
