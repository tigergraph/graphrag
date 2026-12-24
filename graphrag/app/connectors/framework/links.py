"""Links whose target is not a real record yet, for every source of a graph.

A link is an edge to a record a source may not write itself: another
connector's record (a Zendesk ticket naming a Jira issue) or one outside its
scope (a parent issue in a project that is not ingested). The definition
gives each link edge a mode (``EdgeSpec.link_mode``):

- ``placeholder`` (the default): a placeholder vertex is written for a
  missing target (its ``content_hash`` is ``PLACEHOLDER_HASH``), so the edge
  exists at once. The link stays listed here until the target's own
  connector fills it in.
- ``existing``: the edge is written only once the target is stored. Until
  then the link waits here, and it is written after any sync on the graph
  that stores the target, whatever connector that is.
- ``off``: no link of that edge is written.

The list is one JSON file per graph, next to ``data_sources.json``.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Iterable

# content_hash of a placeholder: not empty, so it is never taken for a
# record whose text did not finish loading, and never equal to a real hash.
PLACEHOLDER_HASH = "placeholder"

_LOCK = threading.Lock()


def _key(entry: dict[str, Any]) -> tuple:
    return (entry["owner"], entry["source_type"], entry["source_id"], entry["edge"], entry["target_type"], entry["target_id"])


class PendingLinks:
    """The waiting links of one graph; kept in memory when ``path`` is None."""

    def __init__(self, path: Path | None = None):
        self.path = path
        self._entries: list[dict[str, Any]] | None = None

    @classmethod
    def for_graph(cls, config_root: str | Path, graphname: str) -> "PendingLinks":
        return cls(Path(config_root) / graphname / "pending_links.json")

    def entries(self) -> list[dict[str, Any]]:
        if self._entries is None:
            self._entries = []
            if self.path is not None and self.path.exists():
                with _LOCK, self.path.open("r", encoding="utf-8") as stream:
                    loaded = json.load(stream)
                self._entries = [entry for entry in loaded.get("links", []) if isinstance(entry, dict)]
        return self._entries

    def save(self) -> None:
        if self.path is None or self._entries is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".json.tmp")
        with _LOCK:
            with temporary.open("w", encoding="utf-8") as stream:
                json.dump({"links": self._entries}, stream, indent=1, sort_keys=True)
            temporary.replace(self.path)

    def replace(self, owner: str, sources: Iterable[tuple[str, str, str]], new: list[dict[str, Any]]) -> None:
        """Drop the owner's entries from these ``(type, id, edge)`` sources
        and add ``new`` (each without its owner)."""
        dropped = set(sources)
        kept = [
            entry
            for entry in self.entries()
            if not (entry["owner"] == owner and (entry["source_type"], entry["source_id"], entry["edge"]) in dropped)
        ]
        seen = {_key(entry) for entry in kept}
        for entry in new:
            entry = {**entry, "owner": owner}
            if _key(entry) not in seen:
                seen.add(_key(entry))
                kept.append(entry)
        self._entries = kept

    def drop(self, owner: str, edges: Iterable[str] | None = None) -> int:
        """Forget the owner's entries (of these edges only, when given)."""
        names = set(edges) if edges is not None else None
        before = len(self.entries())
        self._entries = [
            entry
            for entry in self.entries()
            if not (entry["owner"] == owner and (names is None or entry["edge"] in names))
        ]
        return before - len(self._entries)

    def counts(self, owner: str | None = None) -> dict[str, dict[str, int]]:
        """``{edge: {"pending": n, "placeholder": n}}`` (of one owner)."""
        found: dict[str, dict[str, int]] = {}
        for entry in self.entries():
            if owner is not None and entry["owner"] != owner:
                continue
            kind = "placeholder" if entry.get("placeholder") else "pending"
            found.setdefault(entry["edge"], {"pending": 0, "placeholder": 0})[kind] += 1
        return found
