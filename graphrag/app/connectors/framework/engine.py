"""The one sync loop every connector runs.

Per run:

1. Refuse a disabled source or a graph without the connector's schema.
2. Turn filter values that need it into ids (adapter.resolve).
3. Fetch again the records that failed last time, the records written
   without all their children, and stored records whose text never finished
   loading (empty content_hash).
4. Page through the records changed since the checkpoint minus the overlap,
   keep those the filters allow, and write them.
5. Write links to other connectors' records.

Writing one record (a bundle):

- Each text (the record's own, each comment's) is compared with the hash
  stored on its owner. Unchanged text is left alone. Changed text has the
  owner's hash cleared, then only the chunks that owner reaches by HAS_CHUNK
  deleted, so a ticket change never touches its comments' chunks.
- Children the source no longer returns are deleted with their chunks.
- Vertices and edges are written, then chunks (DocumentChunk + Content and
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

            self._retry(list(sync.failed_ids))
            self._retry(list(sync.pending_ids))
            root = self.definition.root
            unfinished = [
                key
                for key in self.graph.keys_without_hash(root.name, root.key_attribute)
                if key not in self._done
            ]
            self._retry(unfinished)
            self._main_pass()
            self._write_links()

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

    def _main_pass(self) -> None:
        sync = self.source.sync
        since = None
        if sync.checkpoint is not None:
            since = sync.checkpoint - timedelta(seconds=sync.overlap_seconds)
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
        vertices = [_without_hash(vertex) for vertex in bundle.vertices]
        edges = list(bundle.edges) + self._parent_edges(bundle)
        self.graph.upsert(vertices, edges)
        chunk_vertices, chunk_edges, chunks = self._chunk_records(changed_units)
        self.graph.upsert(chunk_vertices, chunk_edges)
        self._embed(chunks)
        for unit in changed_units:
            self.graph.set_attributes(unit.owner_type, unit.owner_id, {HASH_ATTRIBUTE: unit.content_hash})
        self._counts.texts_written += len(changed_units)
        self._counts.chunks_written += len(chunks)
        self._counts.children_deleted += deleted
        return bool(changed_units or deleted)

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

    def _replace_links(self, links) -> None:
        if links.edge_type not in self.graph.edge_types():
            # The other connector's schema is not installed on this graph.
            return
        touched = {source for source in links.pairs if source.startswith(links.source_prefix)}
        touched |= self.graph.sources_with_edge(links.source_type, links.edge_type, links.source_prefix)
        stored = self.graph.existing(links.source_type, sorted(touched))
        self._counts.links_skipped = links.skipped + sum(
            len(targets) for source, targets in links.pairs.items() if source not in stored
        )
        wanted_targets = sorted({target for source in stored for target in links.pairs.get(source, ())})
        missing = set(wanted_targets) - self.graph.existing(links.target_type, wanted_targets)
        if missing:
            self.graph.upsert(
                [VertexRecord(links.target_type, target, dict(links.stubs.get(target, {}))) for target in sorted(missing)],
                [],
            )
        written = 0
        for source in sorted(stored):
            wanted = set(links.pairs.get(source, ()))
            have = {
                target_id
                for target_type, target_id in self.graph.targets(links.source_type, source, links.edge_type)
                if target_type == links.target_type
            }
            written += len(wanted)
            if wanted == have:
                continue
            if have:
                self.graph.delete_edges(links.source_type, source, links.edge_type)
            self.graph.upsert(
                [],
                [EdgeRecord(links.source_type, source, links.edge_type, links.target_type, target) for target in sorted(wanted)],
            )
        self._counts.links_written = written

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
            "last_link_error": sync.last_link_error,
            # New or deleted text needs entity extraction and communities.
            "rebuild_required": bool(counts.chunks_written or counts.children_deleted),
        }


def _without_hash(vertex: VertexRecord) -> VertexRecord:
    if HASH_ATTRIBUTE not in vertex.attributes:
        return vertex
    attributes = {key: value for key, value in vertex.attributes.items() if key != HASH_ATTRIBUTE}
    return VertexRecord(vertex.vertex_type, vertex.vertex_id, attributes)
