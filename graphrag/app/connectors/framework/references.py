"""References between the records of any connectors on a graph.

A connector never names another connector's ids. Each definition says how
its own records are named elsewhere (``RecordSpec.recognized_by``: URL and
key patterns, the id they give, values they must match). The framework
runs the recognizers of every connector known on the graph over the text
of each record it writes, and over explicit references such as Zendesk's
Jira-integration rows, and writes one ``REFERENCES`` edge per record named:

- ``origin`` says where it came from: ``text`` (found while the record was
  written) or ``inventory`` (an inventory the source keeps). Each pass
  replaces only its own edges.
- ``via`` is ``url``, ``key`` or ``field``.

A record that is named but not ingested yet gets a placeholder with what
is known (``content_hash`` is ``placeholder``); its connector fills it in
later through the same id. A reference that cannot be written yet (the
other connector's schema is not on the graph, or a key is not known to be
real) waits in ``references.json`` with every URL no connector recognizes.
After each sync and each schema install the waiting ones are checked again,
so links appear whatever order connectors are installed and ingested in,
including a custom connector added later.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .definition import ConnectorDefinition, RecognizedBy, RecognizerPattern, RecordSpec
from .expr import Scope, as_text, check, render, render_id, render_text
from .records import EdgeRecord, VertexRecord

logger = logging.getLogger(__name__)

REFERENCES = "REFERENCES"
REFERENCE_ATTRIBUTES = (("origin", "STRING"), ("via", "STRING"))
PLACEHOLDER_HASH = "placeholder"
HASH_ATTRIBUTE = "content_hash"
# A URL in text: kept when no connector recognizes it yet.
_URL = re.compile(r"https?://[^\s<>\"'`)\]}|]+")
# At most this many waiting references per record, so text full of
# key-like words (UTF-8, ISO-9001) cannot grow the store without bound.
MAX_WAITING_PER_RECORD = 100

_LOCK = threading.Lock()


@dataclass(frozen=True)
class Reference:
    """A record named by another: its type and the values of its
    recognizer's named groups (``{"key": "ABC-1"}``)."""

    target_type: str
    values: tuple[tuple[str, str], ...]
    via: str
    pattern: int | None = None  # index of the recognizer pattern; None for a field

    @property
    def groups(self) -> dict[str, str]:
        return dict(self.values)


@dataclass
class Target:
    vertex_type: str
    vertex_id: str
    stub: dict[str, Any] = field(default_factory=dict)
    via: str = "key"


# -- the recognizers of every connector ------------------------------------


@dataclass
class _Recognizer:
    definition: ConnectorDefinition
    record: RecordSpec
    spec: RecognizedBy
    compiled: list[tuple[RecognizerPattern, re.Pattern]]


class ReferenceIndex:
    """The recognizers of the given definitions, by record type."""

    def __init__(self, definitions: Iterable[ConnectorDefinition]):
        self.by_type: dict[str, _Recognizer] = {}
        for definition in definitions:
            for record in definition.records:
                if record.recognized_by is None or record.name in self.by_type:
                    continue
                spec = record.recognized_by
                compiled = [(pattern, re.compile(pattern.text)) for pattern in spec.patterns]
                self.by_type[record.name] = _Recognizer(definition, record, spec, compiled)

    def types(self) -> set[str]:
        return set(self.by_type)

    def find(self, texts: Iterable[str]) -> list[Reference]:
        """Every record named in the texts, once each (a URL wins over the
        bare key it contains)."""
        text = "\n".join(as_text(item) for item in texts if item)
        if not text:
            return []
        found: dict[tuple, Reference] = {}
        for vertex_type, recognizer in self.by_type.items():
            for index, (pattern, regex) in enumerate(recognizer.compiled):
                for match in regex.finditer(text):
                    groups = {name: value or "" for name, value in match.groupdict().items()}
                    if not groups:
                        continue
                    reference = Reference(vertex_type, tuple(sorted(groups.items())), pattern.via, index)
                    marker = (vertex_type, _folded(groups))
                    if marker not in found or (pattern.via == "url" and found[marker].via != "url"):
                        found[marker] = reference
        return list(found.values())

    def urls_not_recognized(self, texts: Iterable[str]) -> list[str]:
        """The URLs in the texts that no recognizer matches."""
        urls: list[str] = []
        for text in texts:
            for match in _URL.finditer(as_text(text)):
                url = match.group(0).rstrip(".,;:!?")
                if url not in urls and not self.find([url]):
                    urls.append(url)
        return urls

    def target(self, reference: Reference, known: "KnownValues") -> Target | None:
        """The vertex a reference names, or None while its condition does not
        hold (a key whose project is not known to be real)."""
        recognizer = self.by_type.get(reference.target_type)
        if recognizer is None:
            return None
        groups = reference.groups
        template = recognizer.spec.id
        if reference.pattern is not None:
            pattern = recognizer.spec.patterns[reference.pattern]
            template = pattern.id or template
            if pattern.where:
                scope = Scope(groups, {}, known.tables(recognizer))
                if not check(pattern.where, scope):
                    return None
        scope = Scope(groups)
        vertex_id = render_id(template, scope)
        if not vertex_id:
            return None
        stub = {name: render_text(value, scope) for name, value in recognizer.spec.stub.items()}
        return Target(reference.target_type, vertex_id, {name: value for name, value in stub.items() if value}, reference.via)


def _folded(groups: dict[str, str]) -> tuple:
    return tuple(sorted((name, value.casefold()) for name, value in groups.items()))


# -- values a recognizer accepts --------------------------------------------


class KnownValues:
    """The known sets of each recognizer, read once per pass from the
    graph's configured sources, the cached filter choices, and the graph."""

    def __init__(self, graph, sources: dict[str, list[dict[str, Any]]], choices: dict[str, list[str]]):
        self.graph = graph
        self.sources = sources
        self.choices = choices
        self._tables: dict[str, dict[str, dict[str, bool]]] = {}

    def tables(self, recognizer: _Recognizer) -> dict[str, dict[str, bool]]:
        name = recognizer.record.name
        if name not in self._tables:
            tables: dict[str, dict[str, bool]] = {}
            definition = recognizer.definition
            for known_name, spec in recognizer.spec.known.items():
                values: set[str] = set()
                if spec.source:
                    for entry in self.sources.get(definition.file_key, []):
                        values.update(_values(render(spec.source, Scope(entry))))
                if spec.choices:
                    for key, loaded in self.choices.items():
                        if key.startswith(f"{definition.type}/") and key.endswith(f"/{spec.choices}"):
                            values.update(loaded)
                if spec.stored:
                    try:
                        values.update(self.graph.attribute_values(name, spec.stored))
                    except Exception as exc:
                        logger.debug("known %s.%s not readable: %s", name, spec.stored, exc)
                tables[known_name] = {value: True for value in values if value}
            self._tables[name] = tables
        return self._tables[name]


def _values(value: Any) -> list[str]:
    if value in (None, ""):
        return []
    if isinstance(value, (list, tuple, set)):
        return [as_text(item) for item in value if as_text(item)]
    if isinstance(value, dict):
        return _values(value.get("values"))
    return [as_text(value)]


def graph_sources(config_root: str | Path, graphname: str) -> dict[str, list[dict[str, Any]]]:
    """The configured sources of every connector on the graph, by file key,
    as stored (secrets are not needed)."""
    path = Path(config_root) / graphname / "data_sources.json"
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8") as stream:
            document = json.load(stream)
    except (OSError, ValueError):
        return {}
    return {key: [entry for entry in value if isinstance(entry, dict)] for key, value in document.items() if isinstance(value, list)}


def graph_definitions(config_root: str | Path, graphname: str) -> list[ConnectorDefinition]:
    """Every definition known on the graph: the built-in ones, the custom
    ones saved on the graph, and any a source carries."""
    from .definition import builtin_types, load_builtin

    from .custom import custom_definitions

    found = [load_builtin(name) for name in builtin_types()]
    names = {definition.type for definition in found}
    for definition in custom_definitions(config_root, graphname):
        if definition.type not in names:
            names.add(definition.type)
            found.append(definition)
    for entries in graph_sources(config_root, graphname).values():
        for entry in entries:
            raw = entry.get("definition")
            if not isinstance(raw, dict):
                continue
            try:
                definition = ConnectorDefinition.model_validate(raw)
            except Exception as exc:
                logger.warning("a custom definition on %s is not valid: %s", graphname, exc)
                continue
            if definition.type not in names:
                names.add(definition.type)
                found.append(definition)
    return found


# -- references waiting to be written ---------------------------------------


class ReferenceStore:
    """References of one graph that wait, and the filter choices last
    loaded in the UI; in memory when ``path`` is None."""

    def __init__(self, path: Path | None = None):
        self.path = path
        self._document: dict[str, Any] | None = None

    @classmethod
    def for_graph(cls, config_root: str | Path, graphname: str) -> "ReferenceStore":
        return cls(Path(config_root) / graphname / "references.json")

    def _doc(self) -> dict[str, Any]:
        if self._document is None:
            self._document = {"waiting": [], "choices": {}}
            if self.path is not None and self.path.exists():
                with _LOCK, self.path.open("r", encoding="utf-8") as stream:
                    loaded = json.load(stream)
                self._document["waiting"] = [entry for entry in loaded.get("waiting", []) if isinstance(entry, dict)]
                self._document["choices"] = dict(loaded.get("choices") or {})
        return self._document

    def waiting(self) -> list[dict[str, Any]]:
        return self._doc()["waiting"]

    def choices(self) -> dict[str, list[str]]:
        return self._doc()["choices"]

    def set_choices(self, key: str, values: list[str]) -> None:
        self._doc()["choices"][key] = sorted(set(values))

    def replace(self, owner: str, source: tuple[str, str], origin: str, entries: list[dict[str, Any]]) -> None:
        """The waiting references this owner's record (of one origin) has now."""
        kept = [
            entry
            for entry in self.waiting()
            if not (
                entry.get("owner") == owner
                and (entry.get("source_type"), entry.get("source_id")) == source
                and entry.get("origin") == origin
            )
        ]
        added = 0
        seen = {_entry_key(entry) for entry in kept}
        for entry in entries:
            entry = {**entry, "owner": owner, "source_type": source[0], "source_id": source[1], "origin": origin}
            if _entry_key(entry) in seen or added >= MAX_WAITING_PER_RECORD:
                continue
            seen.add(_entry_key(entry))
            kept.append(entry)
            added += 1
        self._doc()["waiting"] = kept

    def drop_owner(self, owner: str) -> int:
        before = len(self.waiting())
        self._doc()["waiting"] = [entry for entry in self.waiting() if entry.get("owner") != owner]
        return before - len(self.waiting())

    def save(self) -> None:
        if self.path is None or self._document is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".json.tmp")
        with _LOCK:
            with temporary.open("w", encoding="utf-8") as stream:
                json.dump(self._document, stream, indent=1, sort_keys=True)
            temporary.replace(self.path)


def _entry_key(entry: dict[str, Any]) -> tuple:
    return (
        entry.get("owner"),
        entry.get("source_type"),
        entry.get("source_id"),
        entry.get("origin"),
        entry.get("target_type") or "",
        json.dumps(entry.get("values") or {}, sort_keys=True),
        entry.get("url") or "",
    )


def waiting_entry(reference: Reference) -> dict[str, Any]:
    return {"target_type": reference.target_type, "values": reference.groups, "via": reference.via, "pattern": reference.pattern}


def entry_reference(entry: dict[str, Any]) -> Reference | None:
    if not entry.get("target_type"):
        return None
    values = entry.get("values") or {}
    return Reference(entry["target_type"], tuple(sorted(values.items())), entry.get("via") or "key", entry.get("pattern"))


# -- writing references -------------------------------------------------------


class ReferenceWriter:
    """Writes REFERENCES edges and placeholders on one graph."""

    def __init__(self, graph, index: ReferenceIndex, known: KnownValues, store: ReferenceStore):
        self.graph = graph
        self.index = index
        self.known = known
        self.store = store
        self._pairs: set[tuple[str, str]] | None = None
        self._hash: dict[str, bool] = {}
        self.written = 0
        self.placeholders = 0

    def installed(self, source_type: str, target_type: str) -> bool:
        if self._pairs is None:
            pairs = getattr(self.graph, "edge_pairs", None)
            try:
                if pairs is not None:
                    self._pairs = {(source, target) for name, source, target in pairs() if name == REFERENCES}
                else:
                    # A graph that cannot list pairs: the edge type is enough.
                    self._pairs = {("*", "*")} if REFERENCES in self.graph.edge_types() else set()
            except Exception:
                self._pairs = set()
        return (source_type, target_type) in self._pairs or ("*", "*") in self._pairs

    def resolve(self, source: tuple[str, str], references: list[Reference]) -> tuple[dict[tuple[str, str], Target], list[Reference]]:
        """The targets that can be written now, and the references that wait."""
        ready: dict[tuple[str, str], Target] = {}
        waiting: list[Reference] = []
        for reference in references:
            if not self.installed(source[0], reference.target_type):
                waiting.append(reference)
                continue
            target = self.index.target(reference, self.known)
            if target is None:
                waiting.append(reference)
                continue
            if (target.vertex_type, target.vertex_id) == source:
                continue  # a record naming itself
            key = (target.vertex_type, target.vertex_id)
            if key not in ready or (target.via == "url" and ready[key].via != "url"):
                ready[key] = target
        return ready, waiting

    def write(
        self,
        source: tuple[str, str],
        targets: dict[tuple[str, str], Target],
        *,
        origin: str,
        replace: bool,
    ) -> None:
        """Write the source's ``origin`` edges to these targets; with
        ``replace``, delete its other edges of that origin. An edge another
        origin already wrote is left as it is (inventory beats text)."""
        stored = self._edges(source)
        if replace:
            for (target_type, target_id), attributes in stored.items():
                if attributes.get("origin") == origin and (target_type, target_id) not in targets:
                    self.graph.delete_edge(source[0], source[1], REFERENCES, target_type, target_id)
        edges: list[EdgeRecord] = []
        for key, target in targets.items():
            have = stored.get(key)
            if have is not None and have.get("origin") not in (origin, None) and origin == "text":
                continue
            if have is not None and have.get("origin") == origin and have.get("via") == target.via:
                continue
            edges.append(EdgeRecord(source[0], source[1], REFERENCES, target.vertex_type, target.vertex_id, {"origin": origin, "via": target.via}))
        if not edges:
            return
        self._placeholders([targets[(edge.target_type, edge.target_id)] for edge in edges])
        self.graph.upsert([], edges)
        self.written += len(edges)

    def _edges(self, source: tuple[str, str]) -> dict[tuple[str, str], dict[str, Any]]:
        try:
            return {
                (target_type, target_id): dict(attributes or {})
                for target_type, target_id, attributes in self.graph.edges_from(source[0], source[1], REFERENCES)
            }
        except Exception as exc:
            logger.debug("references of %s not readable: %s", source, exc)
            return {}

    def _placeholders(self, targets: list[Target]) -> None:
        by_type: dict[str, list[Target]] = {}
        for target in targets:
            by_type.setdefault(target.vertex_type, []).append(target)
        vertices: list[VertexRecord] = []
        for vertex_type, items in by_type.items():
            stored = self.graph.existing(vertex_type, [item.vertex_id for item in items])
            marker = {HASH_ATTRIBUTE: PLACEHOLDER_HASH} if self._has_hash(vertex_type) else {}
            for item in items:
                if item.vertex_id not in stored:
                    vertices.append(VertexRecord(vertex_type, item.vertex_id, {**item.stub, **marker}))
        if vertices:
            self.graph.upsert(vertices, [])
            self.placeholders += len(vertices)

    def _has_hash(self, vertex_type: str) -> bool:
        if vertex_type not in self._hash:
            probe = getattr(self.graph, "has_attribute", None)
            self._hash[vertex_type] = True if probe is None else bool(probe(vertex_type, HASH_ATTRIBUTE))
        return self._hash[vertex_type]

    # -- a record's text ---------------------------------------------------

    def record_text(self, owner: str, source: tuple[str, str], texts: list[str]) -> int:
        """The references found in one record's text: written, or kept
        waiting. Returns how many wait."""
        references = self.index.find(texts)
        ready, waiting = self.resolve(source, references)
        self.write(source, ready, origin="text", replace=True)
        entries = [waiting_entry(reference) for reference in waiting]
        entries += [{"url": url, "via": "url"} for url in self.index.urls_not_recognized(texts)]
        self.store.replace(owner, source, "text", entries)
        return len(entries)

    # -- the waiting references of every connector ----------------------------

    def resolve_waiting(self, exists) -> int:
        """Write every waiting reference that can be written now, and drop
        those whose record is gone. A URL no connector recognized is tried
        again with the recognizers known now. Returns how many were written."""
        entries = list(self.store.waiting())
        sources: dict[str, set[str]] = {}
        for entry in entries:
            sources.setdefault(entry["source_type"], set()).add(entry["source_id"])
        present = {vertex_type: set(exists(vertex_type, sorted(ids))) for vertex_type, ids in sources.items()}
        kept: list[dict[str, Any]] = []
        writes: dict[tuple[str, str, str, str], dict[tuple[str, str], Target]] = {}
        for entry in entries:
            source = (entry["source_type"], entry["source_id"])
            if source[1] not in present.get(source[0], set()):
                continue  # the record that named it is gone
            if entry.get("target_type"):
                references = [entry_reference(entry)]
            else:
                references = self.index.find([entry.get("url") or ""])
                if not references:
                    kept.append(entry)  # still recognized by no connector
                    continue
            ready, waiting = self.resolve(source, [reference for reference in references if reference is not None])
            base = {name: entry.get(name) for name in ("owner", "source_type", "source_id", "origin")}
            kept.extend({**base, **waiting_entry(reference)} for reference in waiting)
            if ready:
                writes.setdefault((entry["owner"], *source, entry.get("origin") or "text"), {}).update(ready)
        before = self.written
        for (_owner, source_type, source_id, origin), targets in writes.items():
            self.write((source_type, source_id), targets, origin=origin, replace=False)
        self.store._doc()["waiting"] = kept
        return self.written - before


# -- schema -----------------------------------------------------------------------


def reference_pairs(definition: ConnectorDefinition, others: Iterable[ConnectorDefinition], present: set[str]) -> list[tuple[str, str]]:
    """The REFERENCES pairs installing ``definition`` adds: from every
    record that names others (a root whose text is scanned, or the source
    of an inventory) to every recognized record, where one side belongs to
    this definition and the other to it or to a connector whose types are
    already on the graph."""
    folded = {name.casefold() for name in present}
    own = set(definition.vertex_types())
    everyone = [definition] + [other for other in others if other.type != definition.type]

    def on_graph(name: str) -> bool:
        return name in own or name.casefold() in folded

    sources: list[str] = []
    targets: list[str] = []
    for item in everyone:
        if item.references_from_text and on_graph(item.root.name):
            sources.append(item.root.name)
        if item.api is not None and item.api.links is not None and on_graph(item.api.links.source.type):
            sources.append(item.api.links.source.type)
        for record in item.records:
            if record.recognized_by is not None and on_graph(record.name):
                targets.append(record.name)
    pairs: list[tuple[str, str]] = []
    for source in dict.fromkeys(sources):
        for target in dict.fromkeys(targets):
            if (source in own or target in own) and (source, target) not in pairs:
                pairs.append((source, target))
    return pairs
