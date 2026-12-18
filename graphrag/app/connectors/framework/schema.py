"""The graph schema of a connector, built from its definition.

Besides the definition's own vertices and edges, every connector gets:

- ``HAS_CHUNK`` from each record type with text to ``DocumentChunk``. The
  text of a record is stored only in its chunks, and this edge says which
  chunks a record owns, so a changed record replaces only its own chunks.
- each child's ``parent_edge`` from the root (``HAS_COMMENT`` for comments),
  so a structured query reaches every comment of a ticket.
- ``CONTAINS_ENTITY`` from ``Document`` and ``DocumentChunk`` to each record
  type with text, which hybrid search walks.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import common
from common.db.schema_utils import SchemaProposal, apply_proposal, gsql_output_error, read_existing_schema
from connectors.schema_reuse import can_reuse_vertex
from connectors.schema_status import attribute_types, evaluate_proposal

from .definition import ConnectorDefinition

HAS_CHUNK = "HAS_CHUNK"
HAS_COMMENT = "HAS_COMMENT"

# Queries a connector graph gets with its schema, and when: record_comments
# reads a record's comments with their text, for any connector whose
# children hang off the root by HAS_COMMENT.
RECORD_COMMENTS = "record_comments"
_QUERY_DIR = Path(common.__file__).resolve().parent / "gsql" / "connectors"


def queries(definition: ConnectorDefinition) -> list[str]:
    """The bundled queries this connector's schema needs."""
    if any(child.parent_edge == HAS_COMMENT for child in definition.children()):
        return [RECORD_COMMENTS]
    return []


def installed_queries(conn) -> set[str] | None:
    """Names of the queries installed on the graph, or None if unknown."""
    try:
        endpoints = conn.getInstalledQueries() or {}
    except Exception:
        return None
    return {str(endpoint).rstrip("/").rsplit("/", 1)[-1] for endpoint in endpoints}


def install_queries(conn, graphname: str, names: list[str]) -> list[str]:
    """Create and install the named bundled queries; returns their names."""
    from common.db.query_install import install_query_set

    if not names:
        return []
    for name in names:
        body = (_QUERY_DIR / f"{name}.gsql").read_text()
        out = conn.gsql(f"USE GRAPH {graphname}\nBEGIN\n{body}\nEND\n")
        error = gsql_output_error(out) if isinstance(out, str) else None
        if error:
            raise RuntimeError(f"Query {name} did not compile: {error[:400]}")
    install_query_set(conn, list(names))
    return list(names)


def proposal(definition: ConnectorDefinition, existing_vertices: set[str] | None = None) -> SchemaProposal:
    folded = {name.casefold() for name in (existing_vertices or set())}
    result = SchemaProposal(domain_label=definition.label)
    for record in definition.records:
        result.add_vertex(record.name, record.description, record.attribute_pairs())
    root = definition.root
    for child in definition.children():
        result.add_edge_pair(
            child.parent_edge,
            root.name,
            child.name,
            f"A {child.name} of this {root.name}.",
        )
    for record in definition.records:
        if record.has_text:
            result.add_edge_pair(
                HAS_CHUNK,
                record.name,
                "DocumentChunk",
                "The chunks that hold this record's text.",
            )
    for edge in definition.edges:
        if edge.requires_type and edge.requires_type.casefold() not in folded:
            continue
        result.add_edge_pair(edge.name, edge.source, edge.target, edge.description)
    return result


def contains_pairs(definition: ConnectorDefinition) -> tuple[tuple[str, str, str], ...]:
    return tuple(
        ("CONTAINS_ENTITY", container, record.name)
        for record in definition.records
        if record.has_text
        for container in ("Document", "DocumentChunk")
    )


def status(conn, definition: ConnectorDefinition) -> dict[str, Any]:
    """installed, incomplete, not_installed, conflict or not_initialized."""
    existing = read_existing_schema(conn)
    result = evaluate_proposal(conn, proposal(definition, existing.vertex_types), contains_pairs(definition))
    wanted = queries(definition)
    if wanted and result["status"] == "installed":
        installed = installed_queries(conn)
        missing = [name for name in wanted if installed is not None and name not in installed]
        if missing:
            result["missing"]["queries"] = missing
            result["status"] = "incomplete"
    return result


def drop_reused_vertices(schema: SchemaProposal, conn) -> list[str]:
    """Leave out proposed vertex types that safely match an installed one,
    and return their names."""
    installed = {}
    for name in conn.getVertexTypes() or []:
        installed[str(name)] = attribute_types(conn.getVertexType(name) or {})
    reused: list[str] = []
    kept = []
    for vertex in schema.vertices:
        wanted = {attribute.name: attribute.type for attribute in vertex.attributes}
        match = next(
            (name for name, attributes in installed.items() if can_reuse_vertex(vertex.name, wanted, name, attributes)),
            None,
        )
        if match is None:
            kept.append(vertex)
        else:
            reused.append(vertex.name)
    schema.vertices = kept
    return reused


def install(conn, graphname: str, definition: ConnectorDefinition) -> dict[str, Any]:
    existing = read_existing_schema(conn)
    schema = proposal(definition, existing.vertex_types)
    reused = drop_reused_vertices(schema, conn)
    result = apply_proposal(conn, graphname, schema, link_vertices=reused)
    wanted = queries(definition)
    if wanted:
        installed = installed_queries(conn) or set()
        missing = [name for name in wanted if name not in installed]
        result = dict(result or {})
        result["queries_installed"] = install_queries(conn, graphname, missing)
    return result
