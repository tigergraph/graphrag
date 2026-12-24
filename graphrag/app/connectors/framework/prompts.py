"""Prompt guidance built from connector definitions, the same way for every
connector.

A definition's ``prompts`` section (PromptSpec) is data: what the source's
records are, the words that name it, and its own planner, query and answer
rules. This module fills the placeholders in those texts from the
definition's schema, adds the lines every connector gets (which types and
edges it covers), and writes the cross-source guidance from the REFERENCES
pairs between installed connectors and each record type's recognizer. No
connector is named here.
"""

from __future__ import annotations

import logging
import re
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Iterable

from .definition import HASH_ATTRIBUTE, ConnectorDefinition, definition_files
from .references import REFERENCES, reference_pairs

logger = logging.getLogger(__name__)

STEPS = ("planner", "query", "answer")
_HEADINGS = {"planner": "guidance", "query": "query guidance", "answer": "answer guidance"}
_PLACEHOLDER = re.compile(r"\{(name|edges|attributes:[A-Za-z][A-Za-z0-9_]*)\}")


class SourcePrompts:
    """One connector's guidance, rendered from its definition."""

    def __init__(self, definition: ConnectorDefinition):
        self.definition = definition
        self.spec = definition.prompts
        self.type = definition.type
        self.name = self.spec.name
        patterns = list(self.spec.selected_by)
        for record in definition.records:
            if record.recognized_by is not None:
                patterns += [pattern.text for pattern in record.recognized_by.patterns]
        self._selectors = [re.compile(pattern, re.IGNORECASE) for pattern in patterns]
        self._also = [re.compile(rf"\b{re.escape(word)}s?\b", re.IGNORECASE) for word in self.spec.also_selected_by]
        self.own_types = {record.name for record in definition.records if record.role != "entity"}
        self.shared_types = {record.name for record in definition.records if record.role == "entity"}

    # -- selection ---------------------------------------------------------

    def selects(self, text: str) -> bool:
        return any(pattern.search(text) for pattern in self._selectors)

    def also_selected(self, text: str) -> bool:
        return any(pattern.search(text) for pattern in self._also)

    def rewrite(self, text: str) -> str:
        for rule in self.spec.rewrites:
            text = re.sub(rule.pattern, rule.replace, text)
        return text

    # -- text --------------------------------------------------------------

    def render(self, text: str) -> str:
        def fill(match: re.Match) -> str:
            key = match.group(1)
            if key == "name":
                return self.name
            if key == "edges":
                return edge_list(self.definition.edges)
            record = key.split(":", 1)[1]
            try:
                spec = self.definition.record(record)
            except KeyError:
                return match.group(0)
            return ", ".join(a.name for a in spec.attributes if a.name != HASH_ATTRIBUTE)

        return _PLACEHOLDER.sub(fill, text)

    def covers(self) -> str:
        types = self.definition.vertex_types()
        edges = list(dict.fromkeys(edge.name for edge in self.definition.edges))
        return f"Applies to {_join(types)}, and the edges {_join(edges)}."

    def guidance(self, step: str) -> str:
        lines = getattr(self.spec, step)
        if not lines:
            return ""
        heading = f"## {self.name} {_HEADINGS[step]}"
        body = [self.covers()] if step == "planner" else []
        body += [f"- {self.render(line)}" for line in lines]
        return "\n".join([heading] + body)

    def identifier(self, number: str) -> str:
        return self.render(self.spec.identifier).replace("{number}", number)

    def field_notes(self, present: set[str]) -> list[str]:
        return [f"- {vertex}: {self.render(note)}" for vertex, note in self.spec.field_notes.items() if vertex in present]


def edge_list(edges) -> str:
    seen: list[str] = []
    for edge in edges:
        text = f"({edge.source})-[:{edge.name}]->({edge.target})"
        if text not in seen:
            seen.append(text)
    return ", ".join(seen)


def _join(items: list[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + ", and " + items[-1]


# -- which connectors -------------------------------------------------------

# The graph a question is about, when the caller knows it: its custom
# connectors take part too. Built-in connectors always do.
_GRAPH: ContextVar[str] = ContextVar("connector_prompt_graph", default="")
_CONFIG_ROOT = Path("configs/graph_configs")
_cache: dict[tuple, list[SourcePrompts]] = {}


@contextmanager
def for_graph(graphname: str, config_root: str | Path | None = None):
    """Choose guidance for ``graphname`` inside the block."""
    global _CONFIG_ROOT
    if config_root is not None:
        _CONFIG_ROOT = Path(config_root)
    token = _GRAPH.set(graphname or "")
    try:
        yield
    finally:
        _GRAPH.reset(token)


_GRAPH_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*")


class GraphFromPath:
    """ASGI middleware: guidance for a request covers the custom connectors
    of the graph its path names (``/{graph}/...`` or ``/ui/{graph}/...``),
    for HTTP and WebSocket requests alike."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        graph = ""
        for part in [p for p in str(scope.get("path") or "").split("/") if p][:3]:
            if _GRAPH_NAME.fullmatch(part) and (_CONFIG_ROOT / part).is_dir():
                graph = part
                break
        token = _GRAPH.set(graph)
        try:
            return await self.app(scope, receive, send)
        finally:
            _GRAPH.reset(token)


def _definition_files() -> list[Path]:
    files = definition_files()
    graph = _GRAPH.get()
    if graph:
        files.append(_CONFIG_ROOT / graph / "data_sources.json")
    return files


def installed() -> list[SourcePrompts]:
    """The connectors guidance is built from: every built-in definition, and
    the custom ones of the current graph, with a ``prompts`` section. Read
    again when a file changes."""
    files = _definition_files()
    key = tuple((str(path), path.stat().st_mtime_ns if path.exists() else 0) for path in files)
    if key not in _cache:
        from .references import graph_definitions

        graph = _GRAPH.get()
        if graph:
            definitions = graph_definitions(_CONFIG_ROOT, graph)
        else:
            from .definition import builtin_types, load_builtin

            definitions = [load_builtin(name) for name in builtin_types()]
        _cache.clear()
        _cache[key] = [SourcePrompts(d) for d in sorted(definitions, key=lambda d: d.type) if d.prompts is not None]
    return _cache[key]


def by_type() -> dict[str, SourcePrompts]:
    return {source.type: source for source in installed()}


# -- cross-source guidance --------------------------------------------------


def _reference_directions(a: SourcePrompts, b: SourcePrompts, everyone: list[SourcePrompts]) -> list[tuple[str, str]]:
    """The REFERENCES pairs between a's and b's record types."""
    definitions = [source.definition for source in everyone]
    present = {name for d in definitions for name in d.vertex_types()}
    pairs = reference_pairs(a.definition, definitions, present)
    return [
        (source, target)
        for source, target in pairs
        if (source in a.own_types and target in b.own_types) or (source in b.own_types and target in a.own_types)
    ]


def _recognized(source: SourcePrompts, types: set[str]) -> list[str]:
    lines = []
    for record in source.definition.records:
        if record.name in types and record.recognized_by is not None and record.recognized_by.describe:
            lines.append(f"{source.spec.record} ({record.name}): {record.recognized_by.describe}")
    return lines


def _shown(source: SourcePrompts, vertex_type: str, alias: str) -> str:
    fields = source.spec.show.get(vertex_type) or []
    return ", ".join(f"{alias}.{field}" for field in fields) or f"{alias} fields"


def pair_guidance(a: SourcePrompts, b: SourcePrompts, step: str, everyone: list[SourcePrompts]) -> str:
    directions = _reference_directions(a, b, everyone)
    if not directions:
        return ""
    owner = {name: source for source in (a, b) for name in source.own_types}
    heading = f"## {a.name} and {b.name} reference {_HEADINGS[step]}"
    arrows = ", ".join(f"({s})-[:{REFERENCES}]->({t})" for s, t in directions)
    if step == "planner":
        targets = {t for _, t in directions}
        named = _recognized(a, targets) + _recognized(b, targets)
        lines = [
            f"{a.name} and {b.name} records are linked by {REFERENCES}: {arrows}. The edge runs from the "
            "record that names the other: its text names it"
            + (f" ({'; '.join(named)})" if named else "")
            + ", or the source keeps a link to it. Find the named record by its own identifier, follow "
            f"{REFERENCES}, and retrieve the other record's current fields in a separate step; add the "
            "record's text when the answer is what it says about the other record.",
            "A placeholder record, one with only its identifier stored, was named but not ingested; "
            "report it by its identifier.",
        ]
    elif step == "query":
        lines = [
            f"MATCH (x:{s})-[:{REFERENCES}]->(y:{t}) with the named record's identifier, returning "
            f"{_shown(owner[s], s, 'x')}, {_shown(owner[t], t, 'y')}."
            for s, t in directions
        ]
        lines.append("Never compare one source's identifier with another source's identifier.")
    else:
        lines = [
            f"If {REFERENCES} is present, describe each record with its own source's facts, then the link. "
            f"If it is absent, say no stored link between the {a.name} and {b.name} records was found. "
            "A linked record with only its identifier stored was named but not ingested: say so, and "
            "when a tool for its source is configured, fetch its details by that identifier."
        ]
    lines += [a.render(line) for line in a.spec.references.get(step, [])]
    lines += [b.render(line) for line in b.spec.references.get(step, [])]
    return "\n".join([heading] + [f"- {line}" for line in lines])


def linked_types(selected: Iterable[SourcePrompts], everyone: list[SourcePrompts]) -> set[str]:
    """Record types of other connectors that REFERENCES reaches from (or
    into) the selected connectors' records."""
    found: set[str] = set()
    for a in selected:
        for b in everyone:
            if b.type == a.type:
                continue
            for source, target in _reference_directions(a, b, everyone):
                found.update({source, target} & b.own_types)
    return found
