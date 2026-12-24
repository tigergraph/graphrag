"""The graph reads and writes the sync engine needs, over TigerGraph REST."""

from __future__ import annotations

import json
from typing import Any, Protocol

from connectors.stored import stored_values
from connectors.upsert import upsert_payload

from .records import EdgeRecord, VertexRecord

UPSERT_BATCH_SIZE = 500


class GraphIO(Protocol):
    def stored_hashes(self, vertex_type: str, vertex_ids: list[str]) -> dict[str, str]:
        """``{id: content_hash}`` for the ids stored on the graph."""

    def keys_without_hash(self, vertex_type: str, key_attribute: str) -> list[str]:
        """Source ids of stored records whose text never finished loading."""

    def targets(self, vertex_type: str, vertex_id: str, edge_type: str) -> list[tuple[str, str]]:
        """``(type, id)`` at the far end of a vertex's edges of one type."""

    def upsert(self, vertices: list[VertexRecord], edges: list[EdgeRecord]) -> None: ...

    def delete(self, vertex_type: str, vertex_ids: list[str]) -> None: ...

    def set_attributes(self, vertex_type: str, vertex_id: str, attributes: dict[str, Any]) -> None: ...

    def edge_types(self) -> set[str]: ...

    def existing(self, vertex_type: str, vertex_ids: list[str]) -> set[str]:
        """The ids of ``vertex_ids`` stored on the graph."""

    def sources_with_edge(self, vertex_type: str, edge_type: str, prefix: str) -> set[str]:
        """Ids starting with ``prefix`` of the vertices that have an edge of
        ``edge_type``."""

    def delete_edges(self, vertex_type: str, vertex_id: str, edge_type: str) -> None: ...

    def edges_from(self, vertex_type: str, vertex_id: str, edge_type: str) -> list[tuple[str, str, dict[str, Any]]]:
        """``(target type, target id, attributes)`` of the vertex's edges."""
        ...

    def delete_edge(self, source_type: str, source_id: str, edge_type: str, target_type: str, target_id: str) -> None: ...

    def edge_pairs(self) -> set[tuple[str, str, str]]:
        """``(edge, from type, to type)`` of every edge the graph has."""

    def has_attribute(self, vertex_type: str, attribute: str) -> bool:
        """Whether the vertex type has this attribute."""

    def attribute_values(self, vertex_type: str, attribute: str, require: str | None = None) -> set[str]:
        """Distinct values of an attribute of a vertex type, from vertices
        whose ``require`` attribute is set."""


class TigerGraphIO:
    def __init__(self, conn):
        self.conn = conn

    def stored_hashes(self, vertex_type: str, vertex_ids: list[str]) -> dict[str, str]:
        if not vertex_ids:
            return {}
        found = stored_values(self.conn, vertex_type, vertex_ids, "content_hash")
        return {vertex_id: str(value or "") for vertex_id, value in found.items()}

    def keys_without_hash(self, vertex_type: str, key_attribute: str) -> list[str]:
        rows = self.conn.getVertices(vertex_type, select=key_attribute, where='content_hash=""') or []
        keys = []
        for row in rows:
            value = (row.get("attributes") or {}).get(key_attribute)
            if value not in (None, ""):
                keys.append(str(value))
        return keys

    def targets(self, vertex_type: str, vertex_id: str, edge_type: str) -> list[tuple[str, str]]:
        try:
            edges = self.conn.getEdges(vertex_type, vertex_id, edge_type) or []
        except Exception as exc:
            if "is not a valid vertex id" in str(exc):
                return []
            raise
        return [
            (str(edge.get("to_type")), str(edge.get("to_id")))
            for edge in edges
            if edge.get("to_id") is not None
        ]

    def upsert(self, vertices: list[VertexRecord], edges: list[EdgeRecord]) -> None:
        for records, are_edges in ((vertices, False), (edges, True)):
            for start in range(0, len(records), UPSERT_BATCH_SIZE):
                batch = records[start : start + UPSERT_BATCH_SIZE]
                payload = upsert_payload([] if are_edges else batch, batch if are_edges else [])
                result = self.conn.upsertData(json.dumps(payload))
                if isinstance(result, dict) and (result.get("skipped_vertices") or result.get("skipped_edges")):
                    raise RuntimeError("TigerGraph rejected part of the connector upsert")

    def delete(self, vertex_type: str, vertex_ids: list[str]) -> None:
        if vertex_ids:
            self.conn.delVerticesById(vertex_type, list(vertex_ids))

    def set_attributes(self, vertex_type: str, vertex_id: str, attributes: dict[str, Any]) -> None:
        self.conn.upsertVertex(vertex_type, vertex_id, attributes=attributes)

    def edge_types(self) -> set[str]:
        return {str(name) for name in (self.conn.getEdgeTypes() or [])}

    def existing(self, vertex_type: str, vertex_ids: list[str]) -> set[str]:
        if not vertex_ids:
            return set()
        return set(stored_values(self.conn, vertex_type, vertex_ids))

    def sources_with_edge(self, vertex_type: str, edge_type: str, prefix: str) -> set[str]:
        graphname = str(getattr(self.conn, "graphname", "") or "")
        if not graphname:
            raise RuntimeError("The graph connection has no graph name")
        query = (
            f"INTERPRET QUERY() FOR GRAPH {graphname} {{\n"
            f"  start = {{{vertex_type}.*}};\n"
            f"  res = SELECT s FROM start:s -({edge_type})- :t;\n"
            f"  PRINT res;\n"
            f"}}"
        )
        response = self.conn.runInterpretedQuery(query) or []
        rows = response[0].get("res", []) if response else []
        return {
            str(row.get("v_id"))
            for row in rows
            if isinstance(row, dict) and str(row.get("v_id") or "").startswith(prefix)
        }

    def edge_pairs(self) -> set[tuple[str, str, str]]:
        pairs: set[tuple[str, str, str]] = set()
        for name in self.conn.getEdgeTypes() or []:
            name = str(name)
            if name.startswith("reverse_"):
                continue
            metadata = self.conn.getEdgeType(name) or {}
            found = [
                (str(pair.get("From")), str(pair.get("To")))
                for pair in metadata.get("EdgePairs") or []
                if isinstance(pair, dict)
            ]
            if not found and metadata.get("FromVertexTypeName"):
                found = [(str(metadata.get("FromVertexTypeName")), str(metadata.get("ToVertexTypeName")))]
            for source, target in found:
                pairs.add((name, source, target))
                if not metadata.get("IsDirected", True):
                    pairs.add((name, target, source))
        return pairs

    def attribute_values(self, vertex_type: str, attribute: str, require: str | None = None) -> set[str]:
        if vertex_type not in {str(name) for name in (self.conn.getVertexTypes() or [])}:
            return set()
        select = attribute if not require or require == attribute else f"{attribute},{require}"
        rows = self.conn.getVertices(vertex_type, select=select) or []
        values: set[str] = set()
        for row in rows:
            attributes = row.get("attributes") or {}
            value = attributes.get(attribute)
            if value in (None, "") or (require and attributes.get(require) in (None, "")):
                continue
            values.add(str(value))
        return values

    def has_attribute(self, vertex_type: str, attribute: str) -> bool:
        try:
            metadata = self.conn.getVertexType(vertex_type) or {}
        except Exception:
            return False
        names = {str(item.get("AttributeName", "")).casefold() for item in metadata.get("Attributes") or []}
        return attribute.casefold() in names

    def delete_edges(self, vertex_type: str, vertex_id: str, edge_type: str) -> None:
        try:
            self.conn.delEdges(vertex_type, vertex_id, edge_type)
        except Exception as exc:
            if "is not a valid vertex id" not in str(exc):
                raise

    def edges_from(self, vertex_type: str, vertex_id: str, edge_type: str) -> list[tuple[str, str, dict[str, Any]]]:
        try:
            edges = self.conn.getEdges(vertex_type, vertex_id, edge_type) or []
        except Exception as exc:
            if "is not a valid vertex id" in str(exc) or "does not exist" in str(exc):
                return []
            raise
        return [
            (str(edge.get("to_type")), str(edge.get("to_id")), dict(edge.get("attributes") or {}))
            for edge in edges
            if edge.get("to_id") is not None
        ]

    def delete_edge(self, source_type: str, source_id: str, edge_type: str, target_type: str, target_id: str) -> None:
        try:
            self.conn.delEdges(source_type, source_id, edge_type, target_type, target_id)
        except Exception as exc:
            if "is not a valid vertex id" not in str(exc):
                raise
