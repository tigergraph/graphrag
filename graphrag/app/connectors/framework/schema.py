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

from typing import Any

from common.db.schema_utils import SchemaProposal, apply_proposal, read_existing_schema
from connectors.schema_reuse import can_reuse_vertex
from connectors.schema_status import attribute_types, evaluate_proposal

from .definition import ConnectorDefinition

HAS_CHUNK = "HAS_CHUNK"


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
    return evaluate_proposal(conn, proposal(definition, existing.vertex_types), contains_pairs(definition))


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
    return apply_proposal(conn, graphname, schema, link_vertices=reused)
