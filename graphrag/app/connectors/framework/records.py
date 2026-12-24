"""What an adapter hands the sync engine: graph records and the text to chunk."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable


@dataclass(frozen=True)
class VertexRecord:
    vertex_type: str
    vertex_id: str
    attributes: dict[str, Any]


@dataclass(frozen=True)
class EdgeRecord:
    source_type: str
    source_id: str
    edge_type: str
    target_type: str
    target_id: str
    attributes: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Chunk:
    chunk_id: str
    index: int
    text: str


@dataclass
class TextUnit:
    """The text of one record (a ticket, a page, one comment).

    The text is stored only in its chunks. ``owner`` reaches them by
    HAS_CHUNK, and the stored ``content_hash`` on the owner says whether the
    text changed. ``parent`` is the record a comment belongs to: its chunks
    also link to the parent, so search finds the parent from a comment.
    """

    owner_type: str
    owner_id: str
    ctype: str
    content_hash: str
    chunks: list[Chunk]
    parent: tuple[str, str] | None = None


@dataclass
class RecordBundle:
    """One source record (the root, such as a ticket) with its children.

    ``children`` lists, per child vertex type, the ids the source returned
    now. When ``complete`` is true the engine deletes stored children that
    are not in that list. A bundle whose children could not all be fetched is
    written with ``complete`` false and fetched again on the next run.
    """

    key: str
    root_type: str
    root_id: str
    vertices: list[VertexRecord]
    edges: list[EdgeRecord]
    texts: list[TextUnit]
    children: dict[str, list[str]] = field(default_factory=dict)
    updated: datetime | None = None
    complete: bool = True
    # Set when the record could not be read; the engine marks it failed.
    error: str | None = None
    # (type, id) of a vertex -> ids another connector may have stored for
    # the same thing; the engine uses the first one stored instead.
    aliases: dict[tuple[str, str], list[str]] = field(default_factory=dict)
    # Edges written only when the named end ("source" or "target") is
    # already stored.
    stored_only_edges: list[tuple[EdgeRecord, str]] = field(default_factory=list)
    # Placeholders for the targets of links (written only when the source's
    # link mode asks for them and the target is not stored).
    stubs: list[VertexRecord] = field(default_factory=list)
    # Every text of the record (comments included), searched for references
    # to other records.
    mention_texts: list[str] = field(default_factory=list)


def content_hash(payload: Any) -> str:
    """A stable hash of JSON-like data."""
    encoded = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def make_chunks(owner_id: str, pieces: Iterable[str]) -> list[Chunk]:
    """Chunks with ids ``{owner_id}:chunk:{index}:{sha12}``.

    The digest makes a changed text get new ids, so a half-finished rewrite
    never mixes old and new chunks under one id. Empty pieces are dropped but
    keep their index, as the connectors did before.
    """
    chunks: list[Chunk] = []
    for index, piece in enumerate(pieces):
        text = str(piece).strip()
        if not text:
            continue
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
        chunks.append(Chunk(f"{owner_id}:chunk:{index}:{digest}", index, text))
    return chunks
