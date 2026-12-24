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
from .references import REFERENCE_ATTRIBUTES, REFERENCES, reference_pairs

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


def proposal(
    definition: ConnectorDefinition,
    existing_vertices: set[str] | None = None,
    others: list[ConnectorDefinition] | None = None,
) -> SchemaProposal:
    """The connector's schema. ``others`` are the other definitions known on
    the graph (default: the built-in ones): their records on the graph and
    this connector's are joined by REFERENCES in both directions."""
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
        attributes = [(attribute.name, attribute.type) for attribute in edge.attributes]
        if attributes:
            result.add_edge_pair(edge.name, edge.source, edge.target, edge.description, attributes)
        else:
            result.add_edge_pair(edge.name, edge.source, edge.target, edge.description)
    if others is None:
        from .definition import builtin_types, load_builtin

        others = [load_builtin(name) for name in builtin_types()]
    for source, target in reference_pairs(definition, others, existing_vertices or set()):
        result.add_edge_pair(
            REFERENCES,
            source,
            target,
            "This record names that one (a URL or key in its text, or a link the source keeps). "
            "origin: text or inventory; via: url, key or field.",
            list(REFERENCE_ATTRIBUTES),
        )
    return result


def contains_pairs(definition: ConnectorDefinition) -> tuple[tuple[str, str, str], ...]:
    return tuple(
        ("CONTAINS_ENTITY", container, record.name)
        for record in definition.records
        if record.has_text
        for container in ("Document", "DocumentChunk")
    )


def preview(schema: SchemaProposal, existing) -> dict[str, list[dict[str, Any]]]:
    """What installing adds on top of the graph's schema: each vertex and
    edge type, and whether it is new, already on the graph, or on the graph
    without some of its attributes or vertex pairs."""
    vertex_types = {name.casefold(): name for name in existing.vertex_types}
    vertices = []
    for vertex in schema.vertices:
        stored = vertex_types.get(vertex.name.casefold())
        attributes = [attribute.to_dict() for attribute in vertex.attributes]
        missing: list[str] = []
        if stored is None:
            state = "new"
        else:
            known = existing.vertex_attributes.get(stored)
            missing = [a["name"] for a in attributes if known is not None and a["name"] not in known]
            state = "extended" if missing else "exists"
        vertices.append(
            {"name": vertex.name, "description": vertex.description, "attributes": attributes, "state": state, "adds": missing}
        )
    edges = []
    for edge in schema.edges:
        stored_pairs = {tuple(pair) for pair in existing.edge_pairs.get(edge.name, set())}
        pairs = [{"from": source, "to": target} for source, target in edge.pairs]
        new_pairs = [pair for pair in pairs if (pair["from"], pair["to"]) not in stored_pairs]
        if edge.name not in existing.edge_pairs:
            state = "new"
        else:
            state = "extended" if new_pairs else "exists"
        edges.append(
            {
                "name": edge.name,
                "description": edge.description,
                "pairs": pairs,
                "attributes": [attribute.to_dict() for attribute in edge.attributes],
                "state": state,
                "adds": [f"{pair['from']} -> {pair['to']}" for pair in new_pairs] if state == "extended" else [],
            }
        )
    return {"vertices": vertices, "edges": edges}


def status(conn, definition: ConnectorDefinition, others: list[ConnectorDefinition] | None = None) -> dict[str, Any]:
    """installed, incomplete, not_installed, conflict or not_initialized,
    with a preview of what installing adds to the graph's schema."""
    existing = read_existing_schema(conn)
    schema = proposal(definition, existing.vertex_types, others)
    result = evaluate_proposal(conn, schema, contains_pairs(definition))
    result["preview"] = preview(schema, existing)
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


def install(conn, graphname: str, definition: ConnectorDefinition, others: list[ConnectorDefinition] | None = None) -> dict[str, Any]:
    existing = read_existing_schema(conn)
    schema = proposal(definition, existing.vertex_types, others)
    reused = drop_reused_vertices(schema, conn)
    result = apply_proposal(conn, graphname, schema, link_vertices=reused)
    wanted = queries(definition)
    if wanted:
        installed = installed_queries(conn) or set()
        missing = [name for name in wanted if name not in installed]
        result = dict(result or {})
        result["queries_installed"] = install_queries(conn, graphname, missing)
    return result
