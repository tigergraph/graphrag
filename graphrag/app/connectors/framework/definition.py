"""Connector definitions: the metadata that describes one kind of source.

A built-in definition ships in ``connectors/definitions/``, as one file
``<type>.json`` or as a folder ``<type>/`` with three (see ``PARTS``). A
custom connector's definition is saved on its graph (see custom.py). All are
validated by ``ConnectorDefinition``.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, ValidationError, field_validator, model_validator

from . import shared_types
from .rest_spec import EdgeMap, RecordMap, RestSpec
from .spec_base import Spec, explain

DEFINITIONS_DIR = Path(__file__).resolve().parent.parent / "definitions"

# The files of a definition written as a folder, and the settings each holds.
PARTS = {
    "schema.json": ("records", "edges"),
    "loading.json": (
        "label", "version", "file_key", "adapter", "connection", "store_secrets", "api", "checkpoint", "filters",
        "scope_resets_checkpoint", "errors", "references_from_text", "ui",
    ),
    "queries.json": ("prompts",),
}

_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
_TYPE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_ATTRIBUTE_TYPES = {"STRING", "INT", "UINT", "DOUBLE", "FLOAT", "BOOL", "DATETIME"}
# Comment text lives only in chunks, so a child record that has text cannot
# also keep it as an attribute.
_TEXT_ATTRIBUTES = {"body", "text", "content"}
HASH_ATTRIBUTE = "content_hash"


class ConnectionField(Spec):
    name: str
    label: str = ""
    kind: Literal["text", "email", "url", "secret"] = "text"
    required: bool = True
    # A locked field cannot change once the source has been used, so the
    # records it wrote never get mixed with another account's.
    locked: bool = False
    # Clean-up applied when a source is saved: lowercase, then drop a
    # suffix (".zendesk.com" from "acme.zendesk.com"), then check the value
    # against ``pattern``; ``hint`` is the error text when it does not match.
    placeholder: str = ""
    lowercase: bool = False
    strip_prefix: str | list[str] = ""
    strip_suffix: str | list[str] = ""
    pattern: str = ""
    hint: str = ""

    @field_validator("pattern")
    @classmethod
    def valid_pattern(cls, value: str) -> str:
        if value:
            re.compile(value)
        return value

    def clean(self, value: Any) -> str:
        text = "" if value is None else str(value).strip()
        if self.lowercase:
            text = text.lower()
        for prefix in _as_list(self.strip_prefix):
            if prefix and text.lower().startswith(prefix.lower()):
                text = text[len(prefix):]
                break
        for suffix in _as_list(self.strip_suffix):
            if suffix and text.lower().endswith(suffix.lower()):
                text = text[: -len(suffix)]
        if text and self.pattern and not re.fullmatch(self.pattern, text):
            raise ValueError(self.hint or f"{self.name} is not valid")
        return text

    @property
    def secret(self) -> bool:
        return self.kind == "secret"


def _as_list(value: str | list[str]) -> list[str]:
    return [value] if isinstance(value, str) else list(value)


class AttributeSpec(Spec):
    name: str
    type: str = "STRING"

    @field_validator("type")
    @classmethod
    def known_type(cls, value: str) -> str:
        value = value.upper()
        if value not in _ATTRIBUTE_TYPES:
            raise ValueError(f"attribute type must be one of {sorted(_ATTRIBUTE_TYPES)}")
        return value


class RecognizerPattern(Spec):
    """A way this record is named in any text: a URL or a key.

    ``text`` is a regex whose named groups fill the id template. ``where``
    is a condition over the groups that must hold, usually membership in a
    known set (``{key|before:-} in @project``); until it holds the match
    waits and is checked again after later syncs.
    """

    text: str
    via: Literal["url", "key"] = "key"
    id: str | None = None  # template over the groups; default the block's id
    where: str | None = None

    @field_validator("text")
    @classmethod
    def compiles(cls, value: str) -> str:
        re.compile(value)
        return value


class KnownValues(Spec):
    """Values a recognizer accepts, gathered without calling the source:
    a template over each configured source of this connector on the graph
    (``{scope.project}``, ``{connection.site}``), the choices of a filter
    last loaded in the UI, and an attribute of the stored records."""

    source: str | None = None
    choices: str | None = None
    stored: str | None = None


class RecognizedBy(Spec):
    """How any connector's text or fields name a record of this type, so
    every connector on the graph can reference it (see references.py)."""

    id: str  # template over the named groups
    patterns: list[RecognizerPattern] = Field(default_factory=list)
    known: dict[str, KnownValues] = Field(default_factory=dict)
    # Attributes of a placeholder written before the record is ingested.
    stub: dict[str, str] = Field(default_factory=dict)
    # In words, what text names a record of this type, e.g. "an issue key
    # such as ABC-123 of a known project, or a /browse/ URL"; told to the LLM.
    describe: str = ""


class RecordSpec(Spec):
    """One vertex type the connector writes.

    ``root`` is the main record a page of results holds (a ticket, an issue,
    a page). ``child`` records belong to the root (comments, changes) and are
    reached from it by ``parent_edge``. ``entity`` records are shared
    (people, organizations, attachments) and have no text.
    """

    name: str
    role: Literal["root", "child", "entity"]
    description: str = ""
    # The vertex id (template); a list gives the first that renders without
    # an empty placeholder (a person by email, else by account id).
    id_template: str | list[str]
    # The attribute that holds the source's own id for the record. The
    # engine reads it to fetch a record again after a failed write.
    key_attribute: str | None = None
    attributes: list[AttributeSpec] = Field(default_factory=list)
    has_text: bool = False
    ctype: str | None = None
    parent_edge: str | None = None
    # Ids another connector gives the same thing (a Jira person by account
    # id). When the record's id falls back past the first id_template
    # option (no email) and one of these is stored, that vertex is used.
    same_as: list[str] = Field(default_factory=list)
    # How other records name this one (URLs, keys): see RecognizedBy.
    recognized_by: RecognizedBy | None = None
    # How the REST adapter reads this record from the source's replies.
    map: RecordMap | None = None

    @field_validator("name")
    @classmethod
    def valid_name(cls, value: str) -> str:
        if not _NAME_RE.fullmatch(value):
            raise ValueError(f"record name {value!r} is not a valid vertex type name")
        return value

    @model_validator(mode="after")
    def consistent(self) -> "RecordSpec":
        names = [attribute.name.casefold() for attribute in self.attributes]
        if len(names) != len(set(names)):
            raise ValueError(f"{self.name}: attribute names must be unique")
        if HASH_ATTRIBUTE in names:
            raise ValueError(f"{self.name}: {HASH_ATTRIBUTE} is added by the framework")
        if self.role == "root" and not self.has_text:
            raise ValueError(f"{self.name}: the root record must have text")
        if self.role == "entity" and self.has_text:
            raise ValueError(f"{self.name}: an entity record has no text")
        if self.role == "child" and not self.parent_edge:
            raise ValueError(f"{self.name}: a child record needs parent_edge")
        if self.role != "child" and self.parent_edge:
            raise ValueError(f"{self.name}: only a child record has parent_edge")
        if self.role == "child" and self.has_text:
            stored_text = _TEXT_ATTRIBUTES.intersection(names)
            if stored_text:
                raise ValueError(
                    f"{self.name}: its text is stored only in chunks; "
                    f"remove the attribute {sorted(stored_text)[0]!r}"
                )
        if self.has_text and not self.ctype:
            self.ctype = self.name.casefold()
        if self.key_attribute and self.key_attribute.casefold() not in names:
            raise ValueError(f"{self.name}: key_attribute must be one of its attributes")
        if self.role == "root" and not self.key_attribute:
            raise ValueError(f"{self.name}: the root record needs key_attribute")
        if self.role == "root" and self.map is not None and self.map.each is None:
            self.map.each = ""  # the record itself
        return self

    def attribute_pairs(self) -> list[tuple[str, str]]:
        pairs = [(attribute.name, attribute.type) for attribute in self.attributes]
        if self.has_text:
            pairs.append((HASH_ATTRIBUTE, "STRING"))
        return pairs


class EdgeSpec(Spec):
    name: str
    source: str
    target: str
    description: str = ""
    # Written only when this vertex type exists on the graph, for links to
    # another connector's records (a Zendesk ticket naming a Jira issue).
    requires_type: str | None = None
    # The id of the target when it is a link to a record this source may
    # not have written (another connector's record, or a parent outside the
    # chosen projects), and the attributes of a placeholder written for it
    # (templates). Such an edge is a link.
    target_id_template: str | None = None
    stub: dict[str, str] = Field(default_factory=dict)
    # What a link does when its target is not stored yet (see links.py):
    # "placeholder" writes a placeholder vertex, "existing" waits until the
    # target is stored, "off" writes no link.
    link_mode: Literal["existing", "placeholder", "off"] = "placeholder"
    # The root's stored edges of this type are replaced by the ones found
    # now, so an edge the source dropped (an old owner, a removed link) goes.
    replace: bool = False
    attributes: list[AttributeSpec] = Field(default_factory=list)
    # Where the REST adapter finds this edge in the source's replies.
    map: list[EdgeMap] = Field(default_factory=list)


class CheckpointSpec(Spec):
    field: str
    kind: Literal["updated_time", "cursor"] = "updated_time"
    overlap_seconds: int = Field(default=120, ge=0, le=3600)


class FilterSpec(Spec):
    """One ingestion filter.

    - ``in``: keep records whose value is one of the chosen values.
    - ``include_exclude``: keep (include) or drop (exclude) records whose
      value matches. With ``resolve`` the adapter first turns the entered
      values (emails, names) into the ids the records carry.
    - ``range``: keep records whose time is after / before the bounds.
    - ``query``: text passed to the source's own query language. Only the
      source can apply it, so it has no local check.
    """

    name: str
    label: str = ""
    placeholder: str = ""
    path: str = ""
    op: Literal["in", "include_exclude", "range", "query"]
    value_kind: Literal["string", "email", "date", "enum", "text"] = "string"
    choices: list[str] = Field(default_factory=list)
    resolve: bool = False
    required: bool = False
    pushdown: bool = False

    @model_validator(mode="after")
    def consistent(self) -> "FilterSpec":
        if self.op != "query" and not self.path:
            raise ValueError(f"filter {self.name}: path is required")
        if self.op == "query" and not self.pushdown:
            raise ValueError(f"filter {self.name}: a query filter must be pushed down")
        if self.value_kind == "enum" and not self.choices:
            raise ValueError(f"filter {self.name}: an enum filter needs choices")
        if self.op == "range" and self.value_kind != "date":
            raise ValueError(f"filter {self.name}: a range filter takes dates")
        return self


class PromptRewrite(Spec):
    """A rewrite applied to a question before guidance is chosen, such as
    joining a key the user typed with spaces."""

    pattern: str
    replace: str

    @field_validator("pattern")
    @classmethod
    def valid_pattern(cls, value: str) -> str:
        re.compile(value)
        return value


class PromptSpec(Spec):
    """What the LLM is told about this connector's records. Every text here
    is data: framework/prompts.py builds the planner, query and answer
    guidance from it and from the schema, the same way for every connector.

    Texts may use these placeholders, filled from the definition:
    ``{name}``, ``{attributes:<Record>}`` (the record's attribute names) and
    ``{edges}`` (each edge with its direction). ``{number}`` in
    ``identifier`` is the number the question gives.
    """

    # How users name the source, e.g. "Jira"; headings use it.
    name: str
    # What one root record is called, singular, e.g. "Jira issue".
    record: str
    # Regular expressions that mark a question as about this source. Every
    # recognizer pattern of its records counts too.
    selected_by: list[str] = Field(default_factory=list)
    # Words that add this source when a question already names another.
    also_selected_by: list[str] = Field(default_factory=list)
    # Words for its records and fields that mark a question as about stored
    # records at all.
    record_words: list[str] = Field(default_factory=list)
    # What a question names when it means this source, e.g. "a project, an
    # epic, or an issue key"; used when a question names no source.
    named_by: str = ""
    # The words for one record, most likely meaning first, e.g. ["issue",
    # "ticket"]: a word several sources use is read as the source whose
    # first word it is.
    called: list[str] = Field(default_factory=list)
    # What the number in a record's identifier is, e.g. "the number in an
    # issue key".
    number_is: str = ""
    # How a bare number is looked up in this source ({number}).
    identifier: str = ""
    # What the records are and how a question names them, shown with the
    # graph schema.
    records: str = ""
    # What stored values mean, per record type, shown with the graph schema.
    field_notes: dict[str, str] = Field(default_factory=dict)
    # Per step: the connector's own rules, one bullet per entry.
    planner: list[str] = Field(default_factory=list)
    query: list[str] = Field(default_factory=list)
    answer: list[str] = Field(default_factory=list)
    # Per step: rules added when a question relates this source's records to
    # another source's.
    references: dict[Literal["planner", "query", "answer"], list[str]] = Field(default_factory=dict)
    # Fields returned for a record of this source reached by REFERENCES, per
    # record type, e.g. {"JiraIssue": ["issue_key", "summary", "status"]}.
    show: dict[str, list[str]] = Field(default_factory=dict)
    rewrites: list[PromptRewrite] = Field(default_factory=list)

    @field_validator("selected_by", "also_selected_by")
    @classmethod
    def valid_patterns(cls, values: list[str]) -> list[str]:
        for value in values:
            re.compile(value)
        return values


class ConnectorDefinition(Spec):
    type: str
    label: str  # default: the type, as words
    version: int = 1
    # The key of this connector's sources in data_sources.json; default
    # ``<type>_sources``.
    file_key: str
    adapter: str = "rest"
    connection: list[ConnectionField] = Field(default_factory=list)
    # Save secrets with the source. Off: they are kept in memory only.
    store_secrets: bool = False
    records: list[RecordSpec]
    edges: list[EdgeSpec] = Field(default_factory=list)
    checkpoint: CheckpointSpec
    filters: list[FilterSpec] = Field(default_factory=list)
    # Filter names whose change resets the checkpoint, or "all".
    scope_resets_checkpoint: list[str] | Literal["all"] = "all"
    # Text for HTTP errors, by status code, shown in the UI.
    errors: dict[int, str] = Field(default_factory=dict)
    # Where this connector's records name other records: its root's text
    # (every text of the record, comments included) is scanned with the
    # recognizers of every connector on the graph.
    references_from_text: bool = True
    # How to call the source and read its replies (the REST adapter).
    api: RestSpec | None = None
    # What the LLM is told about this connector's records.
    prompts: PromptSpec | None = None
    ui: dict[str, Any] = Field(default_factory=dict)
    # The UI form this definition was made from, if any (see builder.py).
    draft: dict[str, Any] | None = None

    @model_validator(mode="before")
    @classmethod
    def complete(cls, data: Any) -> Any:
        """Fill what follows from the type, and the shared types."""
        if not isinstance(data, dict):
            return data
        kind = str(data.get("type") or "")
        named = {"label": kind.replace("_", " ").title(), "file_key": f"{kind}_sources"} if kind else {}
        return shared_types.expand({**named, **data})

    @field_validator("type")
    @classmethod
    def valid_type(cls, value: str) -> str:
        if not _TYPE_RE.fullmatch(value):
            raise ValueError("type must be lowercase letters, digits or '_'")
        return value

    @model_validator(mode="after")
    def consistent(self) -> "ConnectorDefinition":
        names = [record.name for record in self.records]
        if len(names) != len(set(names)):
            raise ValueError("record names must be unique")
        roots = [record for record in self.records if record.role == "root"]
        if len(roots) != 1:
            raise ValueError("a definition needs exactly one root record")
        known = set(names)
        for edge in self.edges:
            for end in (edge.source, edge.target):
                if end not in known and end != edge.requires_type:
                    raise ValueError(
                        f"edge {edge.name}: {end} is not a record of this "
                        "connector; set requires_type for a link to another one"
                    )
            if edge.map and edge.target not in known and not edge.target_id_template:
                raise ValueError(f"edge {edge.name}: a link to another connector needs target_id_template")
            if edge.replace and edge.source != self.root.name:
                raise ValueError(f"edge {edge.name}: only edges from the root record can be replaced")
        filter_names = [spec.name for spec in self.filters]
        if len(filter_names) != len(set(filter_names)):
            raise ValueError("filter names must be unique")
        if self.scope_resets_checkpoint != "all":
            unknown = set(self.scope_resets_checkpoint) - set(filter_names)
            if unknown:
                raise ValueError(f"scope_resets_checkpoint names unknown filters {sorted(unknown)}")
        fields = [field.name for field in self.connection]
        if len(fields) != len(set(fields)):
            raise ValueError("connection field names must be unique")
        problems = self._unfilled() if self.api is not None else []
        if problems:
            raise ValueError("\n".join(problems))
        return self

    def _unfilled(self) -> list[str]:
        """What a definition read by the REST adapter leaves without data,
        or names but does not have."""
        assert self.api is not None
        problems = []
        root = self.root
        for record in self.records:
            where = f"records.{record.name}"
            templates = [record.id_template] if isinstance(record.id_template, str) else record.id_template
            if not all("{" in template for template in templates):
                problems.append(f"{where}: id_template must contain a field, such as {{id}}")
            if record.map is None:
                if record.role != "entity":
                    problems.append(f"{where}: add map, which says how its attributes are filled")
                continue
            if record.role == "child" and record.map.each is None:
                problems.append(f"{where}: map needs each, the list its records come from")
            if record.has_text and not record.map.text:
                problems.append(f"{where}: has_text is set, so map needs text")
            names = {attribute.name for attribute in record.attributes}
            for name in record.map.attributes:
                if name not in names:
                    problems.append(f"{where}: map fills {name!r}, which is not one of its attributes")
            if record.role == "root" and record.key_attribute not in record.map.attributes:
                problems.append(f"{where}: map must fill the key attribute {record.key_attribute!r}")
        for edge in self.edges:
            if not edge.map:
                problems.append(f"edges.{edge.name}: add map, which says where the link is found")
            for entry in edge.map:
                for side, end, expected in (("source", entry.source, edge.source), ("target", entry.target, edge.target)):
                    found = root.name if end.ref == "root" else end.record
                    if found != expected:
                        problems.append(f"edges.{edge.name}: the {side} in map is {found}, but the edge says {expected}")
        if "{" not in self.api.key:
            problems.append(f"api.key is a template: write {{{self.api.key}}}")
        filters = {spec.name for spec in self.filters}
        named = [("api.resolve", name) for name in self.api.resolve] + [("api.choices", name) for name in self.api.choices]
        if self.api.since_filter:
            named.append(("api.since_filter", self.api.since_filter))
        problems += [f"{where}: there is no filter called {name!r}" for where, name in named if name not in filters]
        if self.prompts is not None:
            attributes = {record.name: {attribute.name for attribute in record.attributes} for record in self.records}
            for where, name in [("field_notes", n) for n in self.prompts.field_notes] + [("show", n) for n in self.prompts.show]:
                if name not in attributes:
                    problems.append(f"prompts.{where}: {name} is not a record of this connector")
            for name, shown in self.prompts.show.items():
                for attribute in shown:
                    if name in attributes and attribute not in attributes[name]:
                        problems.append(f"prompts.show.{name}: {attribute!r} is not one of its attributes")
        return problems

    @property
    def root(self) -> RecordSpec:
        return next(record for record in self.records if record.role == "root")

    def record(self, name: str) -> RecordSpec:
        for record in self.records:
            if record.name == name:
                return record
        raise KeyError(name)

    def children(self) -> list[RecordSpec]:
        return [record for record in self.records if record.role == "child"]

    def filter(self, name: str) -> FilterSpec:
        for spec in self.filters:
            if spec.name == name:
                return spec
        raise KeyError(name)

    def secret_fields(self) -> list[str]:
        return [field.name for field in self.connection if field.secret]

    def locked_fields(self) -> list[str]:
        return [field.name for field in self.connection if field.locked]

    def link_edges(self) -> list[str]:
        """Names of this connector's own link edges (they have a target id
        template: a parent issue that may not be ingested). References to
        other connectors' records are REFERENCES edges (references.py)."""
        return [edge.name for edge in self.edges if edge.target_id_template]

    def link_mode(self, name: str) -> str:
        try:
            return self.edge(name).link_mode
        except KeyError:
            return "placeholder"

    def vertex_types(self) -> list[str]:
        return [record.name for record in self.records]

    def edge(self, name: str) -> EdgeSpec:
        for spec in self.edges:
            if spec.name == name:
                return spec
        raise KeyError(name)

    def vertex_id(self, record_name: str, item: Any = None, **variables: Any) -> str:
        """The vertex id of a record from its definition's template."""
        from .expr import Scope, render_id

        return render_id(self.record(record_name).id_template, Scope(item, variables))


def definition_files() -> list[Path]:
    """Every file a built-in definition is read from."""
    if not DEFINITIONS_DIR.exists():
        return []
    folders = [path for path in DEFINITIONS_DIR.iterdir() if path.is_dir() and _TYPE_RE.fullmatch(path.name)]
    return sorted([*DEFINITIONS_DIR.glob("*.json"), *(path for folder in folders for path in folder.glob("*.json"))])


def builtin_types() -> list[str]:
    return sorted({path.stem if path.parent == DEFINITIONS_DIR else path.parent.name for path in definition_files()})


def _read_json(path: Path) -> dict[str, Any]:
    where = path.name if path.parent == DEFINITIONS_DIR else f"{path.parent.name}/{path.name}"
    try:
        content = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"{where} is not valid JSON: {exc}") from exc
    if not isinstance(content, dict):
        raise ValueError(f"{where} must hold a JSON object")
    return content


def join_parts(connector_type: str, parts: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """One definition from the files of a folder. A setting in the wrong
    file is an error that names the right one."""
    raw: dict[str, Any] = {"type": connector_type}
    for file, content in parts.items():
        if file not in PARTS:
            raise ValueError(f"{connector_type}/{file}: a connector folder holds {', '.join(PARTS)}")
        for key, value in content.items():
            if key not in PARTS[file]:
                home = next((name for name, keys in PARTS.items() if key in keys), None)
                hint = f"it belongs in {home}" if home else f"use one of: {', '.join(PARTS[file])}"
                raise ValueError(f"{connector_type}/{file}: unknown setting {key!r}; {hint}")
            raw[key] = value
    for file in ("schema.json", "loading.json"):
        if file not in parts:
            raise ValueError(f"{connector_type}/{file} is missing")
    return raw


def raw_builtin(connector_type: str) -> dict[str, Any]:
    """A built-in definition as it is written, its files joined."""
    if not _TYPE_RE.fullmatch(connector_type):
        raise KeyError(connector_type)
    file, folder = DEFINITIONS_DIR / f"{connector_type}.json", DEFINITIONS_DIR / connector_type
    if file.exists() and folder.is_dir():
        raise ValueError(f"{connector_type} is defined twice: {file.name} and the folder {folder.name}/")
    if file.exists():
        return _read_json(file)
    paths = sorted(folder.glob("*.json")) if folder.is_dir() else []
    if not paths:
        raise KeyError(connector_type)
    return join_parts(connector_type, {path.name: _read_json(path) for path in paths})


def parse(raw: Any) -> ConnectorDefinition:
    """A definition, or a ValueError that says what is wrong and where."""
    try:
        return ConnectorDefinition.model_validate(raw)
    except ValidationError as exc:
        raise ValueError(explain(exc, raw)) from exc


def load_builtin(connector_type: str) -> ConnectorDefinition:
    raw = raw_builtin(connector_type)
    try:
        return parse(raw)
    except ValueError as exc:
        raise ValueError(f"The {connector_type} connector definition is not valid:\n{exc}") from exc
