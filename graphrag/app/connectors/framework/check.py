"""A trial read of a connector: a few real records, mapped but not stored.

It shows what an ingest would write for them, and what the definition fills
with nothing, before the schema is installed.
"""

from __future__ import annotations

from typing import Any

from .definition import ConnectorDefinition
from .filters import Filters
from .source import SyncState

SAMPLE = 5
_TEXT_SHOWN = 300


def _short(value: Any) -> Any:
    return f"{value[:_TEXT_SHOWN]}..." if isinstance(value, str) and len(value) > _TEXT_SHOWN else value


def check_records(definition: ConnectorDefinition, adapter, scope: dict[str, Any], limit: int = SAMPLE) -> dict[str, Any]:
    """Read up to ``limit`` records and report what they become. Calls the
    source only; the graph is neither read nor changed."""
    plain = Filters(definition, scope)
    values = plain.to_resolve()
    filters = Filters(definition, scope, adapter.resolve(values) if values else {})
    records: list[dict[str, Any]] = []
    read = 0
    for page in adapter.iter_pages(filters.pushdown(), None, SyncState()):
        read += len(page.records)
        records += [record for record in page.records if filters.matches(record)]
        # Filters the source does not apply can empty a page, but a trial
        # read must not walk the whole source.
        if len(records) >= limit or read >= limit * 100:
            break
    bundles = adapter.to_bundles(records[:limit])
    good = [bundle for bundle in bundles if not bundle.error]

    counts = {record.name: 0 for record in definition.records}
    filled: dict[str, set[str]] = {record.name: set() for record in definition.records}
    examples: dict[str, dict[str, Any]] = {}
    seen: set[tuple[str, str]] = set()
    for bundle in good:
        for vertex in bundle.vertices:
            values_set = {name: value for name, value in vertex.attributes.items() if value not in (None, "")}
            filled[vertex.vertex_type].update(values_set)
            if (vertex.vertex_type, vertex.vertex_id) not in seen:
                seen.add((vertex.vertex_type, vertex.vertex_id))
                counts[vertex.vertex_type] += 1
            if len(values_set) > len(examples.get(vertex.vertex_type, {}).get("attributes", {})):
                examples[vertex.vertex_type] = {
                    "id": vertex.vertex_id, "attributes": {name: _short(value) for name, value in values_set.items()},
                }
    texts: dict[str, str] = {}
    for bundle in good:
        for unit in bundle.texts:
            text = "\n".join(chunk.text for chunk in unit.chunks).strip()
            if len(text) > len(texts.get(unit.owner_type, "")):
                texts[unit.owner_type] = text
    edges = {edge.name: 0 for edge in definition.edges}
    for bundle in good:
        for edge in [*bundle.edges, *(edge for edge, _ in bundle.stored_only_edges)]:
            edges[edge.edge_type] = edges.get(edge.edge_type, 0) + 1

    problems = [f"Record {bundle.key or '(no id)'} could not be read: {bundle.error}" for bundle in bundles if bundle.error]
    notes = []
    if not read:
        problems.append("The source returned no records. Check the list path, where the list is in the reply, and the account's access.")
    elif not records:
        notes.append(f"None of the first {read} records match the filters.")
    if good:
        root = definition.root
        if any(not bundle.key for bundle in good):
            problems.append("api.key finds no id in the records.")
        if not texts.get(root.name):
            problems.append(f"{root.name}: no text was found, so it cannot be searched.")
        if all(bundle.updated is None for bundle in good):
            notes.append(f"No record has a time in {definition.checkpoint.field!r}, so every ingest reads all records again.")
        for record in definition.records:
            if not counts[record.name]:
                notes.append(f"No {record.name} was found in these records.")
                continue
            empty = [attribute.name for attribute in record.attributes if attribute.name not in filled[record.name]]
            if empty:
                notes.append(f"{record.name}: nothing was found for {', '.join(empty)}.")
        found_types = {name for name, count in counts.items() if count}
        for edge in definition.edges:
            if not edges[edge.name] and {edge.source, edge.target} <= found_types:
                notes.append(f"No {edge.name} link was found from {edge.source} to {edge.target}.")
    return {
        "ok": bool(good) and not problems,
        "records_read": len(bundles),
        "types": [
            {"name": record.name, "count": counts[record.name], **examples.get(record.name, {}), "text": _short(texts.get(record.name, ""))}
            for record in definition.records
        ],
        "edges": edges,
        "problems": problems,
        "notes": notes,
    }
