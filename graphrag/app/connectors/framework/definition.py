"""Connector definitions: the metadata that describes one kind of source.

A built-in definition ships as ``connectors/definitions/<type>.json``. A
custom connector's definition is saved inside its own source entry in
``data_sources.json``. Both are validated by ``ConnectorDefinition``.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from .rest_spec import EdgeMap, RecordMap, RestSpec

DEFINITIONS_DIR = Path(__file__).resolve().parent.parent / "definitions"

_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
_TYPE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_ATTRIBUTE_TYPES = {"STRING", "INT", "UINT", "DOUBLE", "FLOAT", "BOOL", "DATETIME"}
# Comment text lives only in chunks, so a child record that has text cannot
# also keep it as an attribute.
_TEXT_ATTRIBUTES = {"body", "text", "content"}
HASH_ATTRIBUTE = "content_hash"


class ConnectionField(BaseModel):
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
    strip_suffix: str = ""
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
        if self.strip_suffix and text.lower().endswith(self.strip_suffix.lower()):
            text = text[: -len(self.strip_suffix)]
        if text and self.pattern and not re.fullmatch(self.pattern, text):
            raise ValueError(self.hint or f"{self.name} is not valid")
        return text

    @property
    def secret(self) -> bool:
        return self.kind == "secret"


class AttributeSpec(BaseModel):
    name: str
    type: str = "STRING"

    @field_validator("type")
    @classmethod
    def known_type(cls, value: str) -> str:
        value = value.upper()
        if value not in _ATTRIBUTE_TYPES:
            raise ValueError(f"attribute type must be one of {sorted(_ATTRIBUTE_TYPES)}")
        return value


class RecordSpec(BaseModel):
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
        return self

    def attribute_pairs(self) -> list[tuple[str, str]]:
        pairs = [(attribute.name, attribute.type) for attribute in self.attributes]
        if self.has_text:
            pairs.append((HASH_ATTRIBUTE, "STRING"))
        return pairs


class EdgeSpec(BaseModel):
    name: str
    source: str
    target: str
    description: str = ""
    # Written only when this vertex type exists on the graph, for links to
    # another connector's records (a Zendesk ticket naming a Jira issue).
    requires_type: str | None = None
    # The id of the target when it belongs to another connector, so this
    # connector names it without importing that one.
    target_id_template: str | None = None
    # Where the REST adapter finds this edge in the source's replies.
    map: list[EdgeMap] = Field(default_factory=list)


class CheckpointSpec(BaseModel):
    field: str
    kind: Literal["updated_time", "cursor"] = "updated_time"
    overlap_seconds: int = Field(default=120, ge=0, le=3600)


class FilterSpec(BaseModel):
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


class ConnectorDefinition(BaseModel):
    type: str
    label: str
    version: int = 1
    # The key of this connector's sources in data_sources.json.
    file_key: str
    adapter: str
    connection: list[ConnectionField]
    store_secrets: bool = True
    records: list[RecordSpec]
    edges: list[EdgeSpec] = Field(default_factory=list)
    checkpoint: CheckpointSpec
    filters: list[FilterSpec] = Field(default_factory=list)
    # Filter names whose change resets the checkpoint, or "all".
    scope_resets_checkpoint: list[str] | Literal["all"] = "all"
    # Text for HTTP errors, by status code, shown in the UI.
    errors: dict[int, str] = Field(default_factory=dict)
    # How to call the source and read its replies (the REST adapter).
    api: RestSpec | None = None
    guidance: dict[str, Any] = Field(default_factory=dict)
    ui: dict[str, Any] = Field(default_factory=dict)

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
        return self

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


def builtin_types() -> list[str]:
    if not DEFINITIONS_DIR.exists():
        return []
    return sorted(path.stem for path in DEFINITIONS_DIR.glob("*.json"))


def load_builtin(connector_type: str) -> ConnectorDefinition:
    if not _TYPE_RE.fullmatch(connector_type):
        raise KeyError(connector_type)
    path = DEFINITIONS_DIR / f"{connector_type}.json"
    if not path.exists():
        raise KeyError(connector_type)
    with path.open("r", encoding="utf-8") as stream:
        return ConnectorDefinition.model_validate(json.load(stream))
