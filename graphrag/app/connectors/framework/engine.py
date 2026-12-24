"""The one sync loop every connector runs.

Per run:

1. Refuse a disabled source or a graph without the connector's schema.
2. Turn filter values that need it into ids (adapter.resolve).
3. Fetch again the records that failed last time, the records written
   without all their children, and stored records whose text never finished
   loading (empty content_hash).
4. Page through the records changed since the checkpoint minus the overlap,
   keep those the filters allow, and write them.
5. Fetch again the records changed only through a child since then (a new
   comment does not change its page's time), when the adapter can say.
6. Write the references the source's own inventory keeps (Zendesk's Jira
   links) as REFERENCES edges (see ``references.py``).
7. Write the waiting own links whose target is now stored (``links.py``),
   and every waiting reference of the graph that can be written now.

Writing one record (a bundle):

- Each text (the record's own, each comment's) is compared with the hash
  stored on its owner. Unchanged text is left alone. Changed text has the
  owner's hash cleared, then only the chunks that owner reaches by HAS_CHUNK
  deleted, so a ticket change never touches its comments' chunks.
- Children the source no longer returns are deleted with their chunks.
- Vertices and edges are written, then the records its text names
  (REFERENCES), then chunks (DocumentChunk + Content and
  their edges), then the chunks are embedded, and only then is the new hash
  written. A run that stops part way leaves an empty hash, which the next
  run picks up.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .adapter import SourceAdapter
from .definition import HASH_ATTRIBUTE, ConnectorDefinition
from .filters import Filters, missing_required
from .graph_io import GraphIO
from .links import PLACEHOLDER_HASH, PendingLinks
from .references import (
    REFERENCES,
    KnownValues,
    Reference,
    ReferenceIndex,
    ReferenceStore,
    ReferenceWriter,
    graph_definitions,
    graph_sources,
    waiting_entry,
)
from .records import Chunk, EdgeRecord, RecordBundle, TextUnit, VertexRecord
from .schema import HAS_CHUNK
from .source import DataSource

logger = logging.getLogger(__name__)

EMBEDDING_BATCH_SIZE = 32
EMBEDDING_CONCURRENCY = 5


@dataclass
class _Counts:
    records_written: int = 0
    records_unchanged: int = 0
    records_filtered: int = 0
    texts_written: int = 0
    chunks_written: int = 0
    children_deleted: int = 0
    links_written: int = 0
    links_skipped: int = 0
    links_pending: int = 0
    links_resolved: int = 0
    references_written: int = 0
    references_waiting: int = 0
    placeholders_written: int = 0


class SyncEngine:
    def __init__(
        self,
        graphname: str,
        source: DataSource,
        definition: ConnectorDefinition,
        adapter: SourceAdapter,
        graph: GraphIO,
        store,
        *,
        embeddings: Any = None,
        schema_status: Callable[[], dict] | None = None,
        now: Callable[[], datetime] | None = None,
        pending: PendingLinks | None = None,
        references: ReferenceStore | None = None,
        definitions: list[ConnectorDefinition] | None = None,
    ):
        self.graphname = graphname
        self.source = source
        self.definition = definition
        self.adapter = adapter
        self.graph = graph
        self.store = store
        self._embeddings = embeddings
        self._schema_status = schema_status
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._counts = _Counts()
        self._done: set[str] = set()
        self._pairs: set[tuple[str, str, str]] | None = None
        if pending is None:
            root = getattr(store, "config_root", None)
            pending = PendingLinks.for_graph(root, graphname) if root is not None else PendingLinks()
        self.pending = pending
        root = getattr(store, "config_root", None)
        if references is None:
            references = ReferenceStore.for_graph(root, graphname) if root is not None else ReferenceStore()
        self.references = references
        if definitions is None:
            if root is not None:
                definitions = graph_definitions(root, graphname)
            else:
                from .definition import builtin_types, load_builtin

                definitions = [load_builtin(name) for name in builtin_types()]
        if all(item.type != definition.type for item in definitions):
            definitions = [definition, *definitions]
        self._index = ReferenceIndex(definitions)
        self._config_root = root
        self._writer: ReferenceWriter | None = None
        self.owner = f"{definition.type}/{source.id}"
        self._link_edges = set(definition.link_edges())
        self._hash_types: dict[str, bool] = {}

    # -- run ---------------------------------------------------------------

    def run(self) -> dict[str, Any]:
        sync = self.source.sync
        try:
            if not self.source.enabled:
                raise ValueError("Cannot sync a disabled data source")
            if self._schema_status is not None:
                state = self._schema_status()
                if state.get("status") != "installed":
                    raise RuntimeError(
                        f"The {self.definition.label} schema is not installed for this graph. "
                        "Install it from Data Sources before synchronization."
                    )
            unset = missing_required(self.definition, self.source.scope)
            if unset:
                raise ValueError(f"Set the {unset[0]} filter before synchronization")
            sync.last_started_at = self._now()
            sync.last_error = None
            sync.progress_checked = 0
            sync.progress_written = 0
            sync.progress_phase = "records"
            self._save()

            plain = Filters(self.definition, self.source.scope)
            values = plain.to_resolve()
            resolved = self.adapter.resolve(values) if values else {}
            self.filters = Filters(self.definition, self.source.scope, resolved)
            use_graph = getattr(self.adapter, "use_graph", None)
            if use_graph is not None:
                use_graph(self.graph)
            since = None
            if sync.checkpoint is not None:
                since = sync.checkpoint - timedelta(seconds=sync.overlap_seconds)

            self._retry(list(sync.failed_ids))
            self._retry(list(sync.pending_ids))
            root = self.definition.root
            unfinished = [
                key
                for key in self.graph.keys_without_hash(root.name, root.key_attribute)
                if key not in self._done
            ]
            self._retry(unfinished)
            self._main_pass(since)
            touched = getattr(self.adapter, "touched", None)
            if touched is not None:
                sync.progress_phase = "children"
                self._retry(touched(self.filters.pushdown(), since))
            self._write_links()
            self._resolve_pending()
            self._resolve_references()

            sync.last_record_count = self._counts.records_written
            sync.last_completed_at = self._now()
            sync.progress_phase = None
            sync.last_error = "some records failed" if sync.failed_ids else None
            self._save()
            return self._result()
        except Exception as exc:
            sync.last_error = str(exc)[:1000]
            sync.progress_phase = None
            self._save()
            raise
        finally:
            self.adapter.close()

    def _main_pass(self, since: datetime | None) -> None:
        sync = self.source.sync
        for page in self.adapter.iter_pages(self.filters.pushdown(), since, sync):
            kept = [record for record in page.records if self.filters.matches(record)]
            self._counts.records_filtered += len(page.records) - len(kept)
            self._note(checked=len(page.records) - len(kept))
            self._write_records(kept)
            if page.cursor is not None:
                sync.cursor = page.cursor
            self._save()

    def _retry(self, keys: list[str]) -> None:
        keys = [key for key in dict.fromkeys(keys) if key not in self._done]
        if not keys:
            return
        sync = self.source.sync
        try:
            records = self.adapter.fetch(keys)
        except Exception as exc:
            logger.warning("%s: fetching %s records again failed: %s", self.source.id, len(keys), exc)
            sync.last_error = str(exc)[:1000]
            return
        found = {self.adapter.record_key(record) for record in records}
        gone = [key for key in keys if key not in found]
        if gone:
            # The source no longer has them; stop retrying.
            self._forget(gone)
        kept = [record for record in records if self.filters.matches(record)]
        dropped = [self.adapter.record_key(record) for record in records if not self.filters.matches(record)]
        self._counts.records_filtered += len(dropped)
        self._forget(dropped)
        self._write_records(kept)
        self._save()

    def _write_records(self, records: list[dict[str, Any]]) -> None:
        if not records:
            return
        sync = self.source.sync
        keys = [self.adapter.record_key(record) for record in records]
        try:
            bundles = self.adapter.to_bundles(records)
        except Exception as exc:
            logger.warning("%s: reading %s records failed: %s", self.source.id, len(records), exc, exc_info=True)
            self._fail(keys, exc)
            return
        for bundle in bundles:
            self._done.add(bundle.key)
            if bundle.error:
                self._fail([bundle.key], RuntimeError(bundle.error))
                continue
            try:
                changed = self._write_bundle(bundle)
            except Exception as exc:
                logger.warning("%s: writing record %s failed", self.source.id, bundle.key, exc_info=True)
                self._fail([bundle.key], exc)
                continue
            sync.failed_ids = [key for key in sync.failed_ids if key != bundle.key]
            if bundle.complete:
                sync.pending_ids = [key for key in sync.pending_ids if key != bundle.key]
            elif bundle.key not in sync.pending_ids:
                sync.pending_ids.append(bundle.key)
            if changed:
                self._counts.records_written += 1
            else:
                self._counts.records_unchanged += 1
            self._note(checked=1, written=1 if changed else 0)
            if bundle.updated is not None and (sync.checkpoint is None or bundle.updated > sync.checkpoint):
                sync.checkpoint = bundle.updated
                sync.last_key = bundle.key

    # -- one record --------------------------------------------------------

    def _write_bundle(self, bundle: RecordBundle) -> bool:
        """Write one record and its children; True when anything changed."""
        changed_units = self._changed_texts(bundle.texts)
        deleted = self._delete_missing_children(bundle) if bundle.complete else 0
        vertices, edges = self._graph_records(bundle)
        edges, stubs, waiting = self._split_links(bundle, vertices, edges)
        for spec in self.definition.edges:
            if spec.replace and spec.source == bundle.root_type and self._installed(spec.name, spec.source, spec.target):
                self.graph.delete_edges(bundle.root_type, bundle.root_id, spec.name)
        self.graph.upsert(vertices + stubs, edges)
        if self.definition.references_from_text:
            self._counts.references_waiting += self.writer.record_text(
                self.owner, (bundle.root_type, bundle.root_id), bundle.mention_texts
            )
        link_sources = {
            (vertex.vertex_type, vertex.vertex_id, edge)
            for vertex in vertices
            for edge in self._link_edges
        }
        self.pending.replace(self.owner, link_sources, waiting)
        chunk_vertices, chunk_edges, chunks = self._chunk_records(changed_units)
        self.graph.upsert(chunk_vertices, chunk_edges)
        self._embed(chunks)
        for unit in changed_units:
            self.graph.set_attributes(unit.owner_type, unit.owner_id, {HASH_ATTRIBUTE: unit.content_hash})
        self._counts.texts_written += len(changed_units)
        self._counts.chunks_written += len(chunks)
        self._counts.children_deleted += deleted
        return bool(changed_units or deleted)

    def _graph_records(self, bundle: RecordBundle) -> tuple[list[VertexRecord], list[EdgeRecord]]:
        """The bundle's vertices and edges as they are written: a person
        another connector already stored under its own id is used as is,
        an edge whose far end must be stored is kept only when it is, and a
        link to another connector's record only when the graph has that
        edge."""
        own = set(self.definition.vertex_types())
        renamed: dict[tuple[str, str], str] = {}
        for (vertex_type, vertex_id), others in bundle.aliases.items():
            stored = self.graph.existing(vertex_type, others)
            chosen = next((other for other in others if other in stored), None)
            if chosen:
                renamed[(vertex_type, vertex_id)] = chosen

        def end(vertex_type: str, vertex_id: str) -> str:
            return renamed.get((vertex_type, vertex_id), vertex_id)

        def moved(edge: EdgeRecord) -> EdgeRecord:
            return EdgeRecord(
                edge.source_type,
                end(edge.source_type, edge.source_id),
                edge.edge_type,
                edge.target_type,
                end(edge.target_type, edge.target_id),
                edge.attributes,
            )

        edges = [moved(edge) for edge in list(bundle.edges) + self._parent_edges(bundle)]
        for edge, side in bundle.stored_only_edges:
            edge = moved(edge)
            vertex_type, vertex_id = (
                (edge.source_type, edge.source_id) if side == "source" else (edge.target_type, edge.target_id)
            )
            if vertex_id in self.graph.existing(vertex_type, [vertex_id]):
                edges.append(edge)
        edges = [
            edge
            for edge in _unique_edges(edges)
            if edge.edge_type in self._link_edges
            or (edge.source_type in own and edge.target_type in own)
            or self._installed(edge.edge_type, edge.source_type, edge.target_type)
        ]
        linked = {(edge.source_type, edge.source_id) for edge in edges} | {(edge.target_type, edge.target_id) for edge in edges}
        vertices = [
            _without_hash(vertex)
            for vertex in bundle.vertices
            if (vertex.vertex_type, vertex.vertex_id) not in renamed
            and (vertex.vertex_type in own or (vertex.vertex_type, vertex.vertex_id) in linked)
        ]
        return vertices, edges

    def _has_hash(self, vertex_type: str) -> bool:
        """Whether the vertex type keeps a content_hash (so a placeholder
        can be told from a real record)."""
        if vertex_type not in self._hash_types:
            check = getattr(self.graph, "has_attribute", None)
            self._hash_types[vertex_type] = True if check is None else bool(check(vertex_type, HASH_ATTRIBUTE))
        return self._hash_types[vertex_type]

    def _real(self, vertex_type: str, vertex_ids: list[str]) -> set[str]:
        """The ids stored as real records, not placeholders."""
        ids = list(dict.fromkeys(vertex_ids))
        if not ids:
            return set()
        try:
            if self._has_hash(vertex_type):
                hashes = self.graph.stored_hashes(vertex_type, ids)
                return {vertex_id for vertex_id, value in hashes.items() if value != PLACEHOLDER_HASH}
            return set(self.graph.existing(vertex_type, ids))
        except Exception as exc:
            # The type is not on this graph (the other connector's schema is
            # not installed).
            logger.debug("%s: cannot read %s vertices: %s", self.source.id, vertex_type, exc)
            return set()

    def _split_links(self, bundle: RecordBundle, vertices: list[VertexRecord], edges: list[EdgeRecord]):
        """Edges written now, placeholders written now, and links that wait,
        by each link edge's mode."""
        written = {(vertex.vertex_type, vertex.vertex_id) for vertex in vertices}
        links = [edge for edge in edges if edge.edge_type in self._link_edges]
        if not links:
            return edges, [], []
        kept = [edge for edge in edges if edge.edge_type not in self._link_edges]
        by_type: dict[str, list[str]] = {}
        for edge in links:
            by_type.setdefault(edge.target_type, []).append(edge.target_id)
        real = {vertex_type: self._real(vertex_type, ids) for vertex_type, ids in by_type.items()}
        stubs_by_key = {(stub.vertex_type, stub.vertex_id): stub for stub in bundle.stubs}
        stubs: dict[tuple[str, str], VertexRecord] = {}
        waiting: list[dict[str, Any]] = []
        for edge in links:
            mode = self.definition.link_mode(edge.edge_type)
            if mode == "off":
                continue
            target = (edge.target_type, edge.target_id)
            installed = self._own_or_installed(edge.edge_type, edge.source_type, edge.target_type)
            if installed and (target in written or edge.target_id in real.get(edge.target_type, set())):
                kept.append(edge)
                continue
            entry = {
                "edge": edge.edge_type,
                "source_type": edge.source_type,
                "source_id": edge.source_id,
                "target_type": edge.target_type,
                "target_id": edge.target_id,
                "attributes": dict(edge.attributes),
                "placeholder": False,
            }
            if mode == "placeholder" and installed:
                kept.append(edge)
                entry["placeholder"] = True
                stored = self.graph.existing(edge.target_type, [edge.target_id])
                if edge.target_id not in stored and target not in stubs:
                    stub = stubs_by_key.get(target)
                    attributes = dict(stub.attributes) if stub else {}
                    if self._has_hash(edge.target_type):
                        attributes[HASH_ATTRIBUTE] = PLACEHOLDER_HASH
                    stubs[target] = VertexRecord(edge.target_type, edge.target_id, attributes)
            waiting.append(entry)
        self._counts.links_pending += sum(1 for entry in waiting if not entry["placeholder"])
        return kept, list(stubs.values()), waiting

    def _resolve_pending(self) -> None:
        """Write every waiting link of the graph whose target is now a real
        record; a placeholder link whose target was filled in is done."""
        try:
            entries = list(self.pending.entries())
            if not entries:
                return
            targets: dict[str, list[str]] = {}
            sources: dict[str, list[str]] = {}
            for entry in entries:
                targets.setdefault(entry["target_type"], []).append(entry["target_id"])
                sources.setdefault(entry["source_type"], []).append(entry["source_id"])
            real = {vertex_type: self._real(vertex_type, ids) for vertex_type, ids in targets.items()}
            present = {}
            for vertex_type, ids in sources.items():
                try:
                    present[vertex_type] = set(self.graph.existing(vertex_type, list(dict.fromkeys(ids))))
                except Exception:
                    present[vertex_type] = set()
            remaining: list[dict[str, Any]] = []
            edges: list[EdgeRecord] = []
            for entry in entries:
                if entry["source_id"] not in present.get(entry["source_type"], set()):
                    continue  # the record that named the link is gone
                if entry["target_id"] not in real.get(entry["target_type"], set()):
                    remaining.append(entry)
                    continue
                if entry.get("placeholder"):
                    continue  # the edge was written with the placeholder
                if not self._own_or_installed(entry["edge"], entry["source_type"], entry["target_type"]):
                    remaining.append(entry)
                    continue
                edges.append(
                    EdgeRecord(
                        entry["source_type"],
                        entry["source_id"],
                        entry["edge"],
                        entry["target_type"],
                        entry["target_id"],
                        dict(entry.get("attributes") or {}),
                    )
                )
            if edges:
                self.graph.upsert([], _unique_edges(edges))
            self._counts.links_resolved = len(entries) - len(remaining)
            self.pending._entries = remaining
            self.pending.save()
        except Exception as exc:
            logger.warning("%s: writing waiting links failed: %s", self.source.id, exc)
            self.source.sync.last_link_error = str(exc)[:1000]

    def _own_or_installed(self, edge_type: str, source_type: str, target_type: str) -> bool:
        own = self.definition.vertex_types()
        if source_type in own and target_type in own:
            return True
        return self._installed(edge_type, source_type, target_type)

    def _installed(self, edge_type: str, source_type: str, target_type: str) -> bool:
        """Whether the graph has this edge between these vertex types."""
        if self._pairs is None:
            pairs = getattr(self.graph, "edge_pairs", None)
            if pairs is not None:
                self._pairs = set(pairs())
            else:
                self._pairs = {(name, "*", "*") for name in self.graph.edge_types()}
        return (edge_type, source_type, target_type) in self._pairs or (edge_type, "*", "*") in self._pairs

    def _changed_texts(self, texts: list[TextUnit]) -> list[TextUnit]:
        by_type: dict[str, list[str]] = {}
        for unit in texts:
            by_type.setdefault(unit.owner_type, []).append(unit.owner_id)
        stored = {
            vertex_type: self.graph.stored_hashes(vertex_type, ids)
            for vertex_type, ids in by_type.items()
        }
        changed: list[TextUnit] = []
        for unit in texts:
            hashes = stored.get(unit.owner_type, {})
            if unit.owner_id in hashes and hashes[unit.owner_id] and hashes[unit.owner_id] == unit.content_hash:
                continue
            if unit.owner_id in hashes:
                # Clear the hash first: if the rewrite stops part way, the
                # next run sees an unfinished record and loads it again.
                self.graph.set_attributes(unit.owner_type, unit.owner_id, {HASH_ATTRIBUTE: ""})
                self._delete_owned_chunks(unit.owner_type, unit.owner_id)
            changed.append(unit)
        return changed

    def _delete_missing_children(self, bundle: RecordBundle) -> int:
        deleted = 0
        for child in self.definition.children():
            current = set(bundle.children.get(child.name, []))
            stored = [
                target_id
                for target_type, target_id in self.graph.targets(bundle.root_type, bundle.root_id, child.parent_edge)
                if target_type == child.name
            ]
            removed = [child_id for child_id in stored if child_id not in current]
            for child_id in removed:
                if child.has_text:
                    self._delete_owned_chunks(child.name, child_id)
            self.graph.delete(child.name, removed)
            deleted += len(removed)
        return deleted

    def _parent_edges(self, bundle: RecordBundle) -> list[EdgeRecord]:
        edges = []
        for child in self.definition.children():
            for child_id in bundle.children.get(child.name, []):
                edges.append(EdgeRecord(bundle.root_type, bundle.root_id, child.parent_edge, child.name, child_id))
        return edges

    def _delete_owned_chunks(self, owner_type: str, owner_id: str) -> None:
        chunk_ids = [
            target_id
            for target_type, target_id in self.graph.targets(owner_type, owner_id, HAS_CHUNK)
            if target_type == "DocumentChunk"
        ]
        # Chunks written before HAS_CHUNK existed are found by their id,
        # which starts with the owner's id.
        prefix = f"{owner_id}:chunk:"
        chunk_ids += [
            target_id
            for target_type, target_id in self.graph.targets(owner_type, owner_id, "reverse_CONTAINS_ENTITY")
            if target_type == "DocumentChunk" and target_id.startswith(prefix)
        ]
        chunk_ids = list(dict.fromkeys(chunk_ids))
        if not chunk_ids:
            return
        self._embedding_store().remove_embeddings(ids=chunk_ids)
        self.graph.delete("DocumentChunk", chunk_ids)
        self.graph.delete("Content", chunk_ids)

    def _chunk_records(self, units: list[TextUnit]) -> tuple[list[VertexRecord], list[EdgeRecord], list[Chunk]]:
        added = int(time.time())
        vertices: list[VertexRecord] = []
        edges: list[EdgeRecord] = []
        chunks: list[Chunk] = []
        for unit in units:
            previous: str | None = None
            for chunk in unit.chunks:
                chunks.append(chunk)
                vertices.append(
                    VertexRecord(
                        "DocumentChunk",
                        chunk.chunk_id,
                        {"idx": chunk.index, "epoch_added": added, "epoch_processing": 0, "epoch_processed": 0},
                    )
                )
                vertices.append(
                    VertexRecord("Content", chunk.chunk_id, {"ctype": unit.ctype, "text": chunk.text, "epoch_added": added})
                )
                edges.append(EdgeRecord("DocumentChunk", chunk.chunk_id, "HAS_CONTENT", "Content", chunk.chunk_id))
                edges.append(EdgeRecord(unit.owner_type, unit.owner_id, HAS_CHUNK, "DocumentChunk", chunk.chunk_id))
                edges.append(EdgeRecord("DocumentChunk", chunk.chunk_id, "CONTAINS_ENTITY", unit.owner_type, unit.owner_id))
                if unit.parent is not None:
                    edges.append(
                        EdgeRecord("DocumentChunk", chunk.chunk_id, "CONTAINS_ENTITY", unit.parent[0], unit.parent[1])
                    )
                if previous is not None:
                    edges.append(EdgeRecord("DocumentChunk", chunk.chunk_id, "IS_AFTER", "DocumentChunk", previous))
                previous = chunk.chunk_id
        return vertices, edges, chunks

    def _embed(self, chunks: list[Chunk]) -> None:
        if not chunks:
            return
        store = self._embedding_store()

        async def embed_all() -> None:
            limit = asyncio.Semaphore(EMBEDDING_CONCURRENCY)

            async def one(batch: list[Chunk]) -> None:
                async with limit:
                    await store.aadd_embeddings(
                        [(chunk.text, []) for chunk in batch],
                        [{"vertex_id": (chunk.chunk_id, "DocumentChunk")} for chunk in batch],
                    )

            await asyncio.gather(
                *(one(chunks[start : start + EMBEDDING_BATCH_SIZE]) for start in range(0, len(chunks), EMBEDDING_BATCH_SIZE))
            )

        asyncio.run(embed_all())
        processed = int(time.time())
        self.graph.upsert(
            [VertexRecord("DocumentChunk", chunk.chunk_id, {"epoch_processed": processed}) for chunk in chunks],
            [],
        )

    # -- links and state ---------------------------------------------------

    def _write_links(self) -> None:
        sync = self.source.sync
        try:
            links = self.adapter.links()
            if links is not None:
                self._replace_links(links)
            sync.last_link_error = None
        except Exception as exc:
            logger.warning("%s: writing links failed: %s", self.source.id, exc)
            sync.last_link_error = str(exc)[:1000]
        self._save()

    @property
    def writer(self) -> ReferenceWriter:
        if self._writer is None:
            sources = graph_sources(self._config_root, self.graphname) if self._config_root is not None else {}
            known = KnownValues(self.graph, sources, self.references.choices())
            self._writer = ReferenceWriter(self.graph, self._index, known, self.references)
        return self._writer

    def _replace_links(self, links) -> None:
        """The inventory's references replace the stored ones of every
        source of this account (only those of origin ``inventory``)."""
        writer = self.writer
        touched = {source for source in links.references if source.startswith(links.source_prefix)}
        if REFERENCES in self.graph.edge_types():
            touched |= self.graph.sources_with_edge(links.source_type, REFERENCES, links.source_prefix)
        stored = self.graph.existing(links.source_type, sorted(touched))
        self._counts.links_skipped = links.skipped + sum(
            len(values) for source, values in links.references.items() if source not in stored
        )
        before = writer.written
        for source_id in sorted(stored):
            source = (links.source_type, source_id)
            references = [
                Reference(links.target_type, tuple(sorted(values.items())), "field")
                for values in links.references.get(source_id, [])
            ]
            ready, waiting = writer.resolve(source, references)
            writer.write(source, ready, origin="inventory", replace=True)
            self.references.replace(self.owner, source, "inventory", [waiting_entry(reference) for reference in waiting])
        self._counts.links_written = writer.written - before

    def _resolve_references(self) -> None:
        """Every waiting reference of the graph, of any connector, that can
        be written now (its record was ingested, its schema installed, or a
        connector that recognizes it was added)."""
        try:
            sources = graph_sources(self._config_root, self.graphname) if self._config_root is not None else {}
            writer = ReferenceWriter(self.graph, self._index, KnownValues(self.graph, sources, self.references.choices()), self.references)
            self._counts.links_resolved += writer.resolve_waiting(self.graph.existing)
            self._counts.references_written += writer.written
            self._counts.placeholders_written += writer.placeholders
        except Exception as exc:
            logger.warning("%s: writing waiting references failed: %s", self.source.id, exc)
            self.source.sync.last_link_error = str(exc)[:1000]
        self._save()

    def _embedding_store(self):
        if self._embeddings is None:
            from common.config import get_embedding_store

            self._embeddings = get_embedding_store(graphname=self.graphname)
        return self._embeddings

    def _fail(self, keys: list[str], exc: Exception) -> None:
        sync = self.source.sync
        for key in keys:
            if key not in sync.failed_ids:
                sync.failed_ids.append(key)
        sync.last_error = f"record {keys[0]} failed: {exc}"[:1000]
        self._save()

    def _forget(self, keys: list[str]) -> None:
        drop = set(keys)
        sync = self.source.sync
        sync.failed_ids = [key for key in sync.failed_ids if key not in drop]
        sync.pending_ids = [key for key in sync.pending_ids if key not in drop]

    def _note(self, *, checked: int, written: int = 0) -> None:
        sync = self.source.sync
        sync.progress_checked += checked
        sync.progress_written += written

    def _save(self) -> None:
        self.store.update_runtime_state(self.graphname, self.source)
        self.pending.save()
        self.references.save()

    def _own_waiting(self) -> list[dict]:
        return [entry for entry in self.references.waiting() if entry.get("owner") == self.owner]

    def _result(self) -> dict[str, Any]:
        counts = self._counts
        sync = self.source.sync
        return {
            "records_written": counts.records_written,
            "records_unchanged": counts.records_unchanged,
            "records_filtered": counts.records_filtered,
            "texts_written": counts.texts_written,
            "chunks_written": counts.chunks_written,
            "children_deleted": counts.children_deleted,
            "failed_ids": list(sync.failed_ids),
            "pending_ids": list(sync.pending_ids),
            "links_written": counts.links_written,
            "links_skipped": counts.links_skipped,
            "links_pending": counts.links_pending,
            "links_resolved": counts.links_resolved,
            "references_written": counts.references_written + (self._writer.written if self._writer else 0),
            # A reference to a known record type that cannot be written yet,
            # and, apart, the URLs no connector recognizes (kept for one added later).
            "references_waiting": len([entry for entry in self._own_waiting() if entry.get("target_type")]),
            "urls_kept": len([entry for entry in self._own_waiting() if not entry.get("target_type")]),
            "placeholders_written": counts.placeholders_written + (self._writer.placeholders if self._writer else 0),
            "last_link_error": sync.last_link_error,
            # New or deleted text needs entity extraction and communities.
            "rebuild_required": bool(counts.chunks_written or counts.children_deleted),
        }


def _unique_edges(edges: list[EdgeRecord]) -> list[EdgeRecord]:
    seen: set[tuple[str, str, str, str, str]] = set()
    unique: list[EdgeRecord] = []
    for edge in edges:
        key = (edge.source_type, edge.source_id, edge.edge_type, edge.target_type, edge.target_id)
        if key not in seen:
            seen.add(key)
            unique.append(edge)
    return unique


def _without_hash(vertex: VertexRecord) -> VertexRecord:
    if HASH_ATTRIBUTE not in vertex.attributes:
        return vertex
    attributes = {key: value for key, value in vertex.attributes.items() if key != HASH_ATTRIBUTE}
    return VertexRecord(vertex.vertex_type, vertex.vertex_id, attributes)
