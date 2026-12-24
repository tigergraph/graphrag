"""A connector definition built from the plain form in the UI.

The user names the connector, says which API it reads and which fields to
keep. This turns those answers (a ``Draft``) into the same definition the
built-in connectors have, so everything after it (schema, sync, references,
prompts) is shared. Nothing here knows any particular source.
"""

from __future__ import annotations

import json
import re
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from common.db.schema_utils import is_reserved_word

from .shared_types import expand_record, shared_types

DRAFT_KEY = "draft"

_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
_PATH = re.compile(r"[A-Za-z0-9_$@-]+(?:\.[A-Za-z0-9_$@-]+)*")
_SLOT = re.compile(r"\{([^{}]*)\}")
# Comment-like records keep their text in chunks only (see definition.py).
_CHUNK_ONLY = {"body", "text", "content"}


class DraftError(ValueError):
    """What is missing or wrong in the form, in the user's words."""


class DraftParam(BaseModel):
    name: str = ""
    value: str = ""


class DraftField(BaseModel):
    name: str = ""  # attribute on the graph
    path: str = ""  # field in the API's reply
    kind: Literal["text", "html", "number", "boolean", "time"] = "text"
    searchable: bool = False  # its text is chunked and embedded
    description: str = ""


class DraftLink(BaseModel):
    """Another thing the record names: a person, a channel, a file.
    ``paths`` says where its values are (``{"id": "author.id"}``): a shared
    type's fields (see shared_types.py), or id and name for a new type."""

    type_name: str = "Person"
    edge: str = ""
    each: str = ""  # the list it is in, when a record can have several
    paths: dict[str, str] = Field(default_factory=dict)


class DraftRecord(BaseModel):
    type_name: str = ""
    description: str = ""
    id_path: str = ""
    fields: list[DraftField] = Field(default_factory=list)
    links: list[DraftLink] = Field(default_factory=list)


class DraftChild(DraftRecord):
    """Records under the main one (comments), already inside it or fetched
    with one more call per record."""

    source: Literal["inside", "call"] = "call"
    inside_path: str = ""
    call_path: str = ""  # {id} is the main record's id
    items: str = ""


class DraftPaging(BaseModel):
    kind: Literal["none", "next_url", "cursor", "page", "offset", "last_id"] = "none"
    field: str = ""  # where the reply keeps the next link or cursor
    param: str = ""
    stop: str = ""  # a field that is true on the last page


class DraftSince(BaseModel):
    """The parameter that asks only for records changed since a time."""

    param: str = ""
    format: Literal["iso", "date", "epoch"] = "iso"
    first: str = ""  # sent on the first run, when there is no such time


class DraftApi(BaseModel):
    base_url: str = ""
    auth: Literal["none", "bearer", "basic", "api_key"] = "bearer"
    header: str = ""
    test_path: str = ""
    list_path: str = ""
    params: list[DraftParam] = Field(default_factory=list)
    items: str = ""
    paging: DraftPaging = Field(default_factory=DraftPaging)
    since: DraftSince = Field(default_factory=DraftSince)


class Draft(BaseModel):
    name: str = ""
    description: str = ""
    api: DraftApi = Field(default_factory=DraftApi)
    record: DraftRecord = Field(default_factory=DraftRecord)
    updated_path: str = ""
    link_template: str = ""  # the record's web address, {id} is its id
    children: list[DraftChild] = Field(default_factory=list)


def connector_type(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    return (slug if slug[:1].isalpha() else f"c_{slug}")[:64] if slug else ""


def _need(value: str, what: str) -> str:
    value = value.strip()
    if not value:
        raise DraftError(f"{what} is required.")
    return value


def _path(value: str, what: str, required: bool = True) -> str:
    value = value.strip()
    if not value and not required:
        return ""
    if not _PATH.fullmatch(_need(value, what)):
        raise DraftError(f"{what}: {value!r} is not a field path. Use names joined by dots, for example author.email.")
    return value


def _name(value: str, what: str) -> str:
    if not _NAME.fullmatch(_need(value, what)):
        raise DraftError(f"{what}: {value!r} must start with a letter and use only letters, digits and _.")
    if is_reserved_word(value.strip()):
        raise DraftError(f"{what}: {value.strip()!r} is a word the database reserves; choose another name.")
    return value.strip()


def _plain(value: str) -> str:
    """User prose, without the braces templates are made of."""
    return re.sub(r"[{}]", "", value).strip()


def _url_path(value: str, what: str, id_slot: str = "") -> str:
    """A path on the API; ``{id}`` becomes ``id_slot`` where it is allowed."""
    value = _need(value, what)
    if "://" in value or value.startswith("//"):
        raise DraftError(f"{what}: give only the part after the API address, for example /api/v1/items.")
    slots = set(_SLOT.findall(value))
    if slots - ({"id"} if id_slot else set()):
        raise DraftError(f"{what}: {'only {id} can be used in braces' if id_slot else 'braces are not allowed here'}.")
    value = value.replace("{id}", id_slot) if id_slot else value
    return value if value.startswith("/") else f"/{value}"


def _param(param: DraftParam) -> Any:
    """A parameter's value; JSON is kept as JSON (see rest_adapter._clean)."""
    text = param.value.strip()
    if text[:1] in ("[", "{"):
        try:
            return json.loads(text)
        except ValueError:
            pass
    if "{" in text or "}" in text:
        raise DraftError(f"Parameter {param.name}: the value is not valid JSON.")
    return text


def _paging(api: DraftApi, id_path: str) -> dict[str, Any] | None:
    paging = api.paging
    if paging.kind == "none":
        return None
    result: dict[str, Any] = {}
    if paging.stop.strip():
        result["stop"] = _path(paging.stop, "Last-page field")
    if paging.kind == "next_url":
        return {**result, "next_url": [_path(paging.field, "Next-page link field")]}
    param = _need(paging.param, "Paging parameter")
    if paging.kind == "page":
        return {**result, "page_param": param}
    if paging.kind == "offset":
        return {**result, "offset_param": param}
    if paging.kind == "cursor":
        cursor = _path(paging.field, "Cursor field")
    else:
        items = _path(api.items, "Where the list is in the reply (needed to page from the last record)")
        cursor = f"{{{items}|last|get:{id_path}}}"
    return {**result, "cursor": cursor, "cursor_param": param, "keep_params": True}


def _since(since: DraftSince) -> dict[str, str]:
    if not since.param.strip():
        return {}
    if re.search(r"[{}|]", since.first):
        raise DraftError("First-run value cannot contain braces or |.")
    step = {"iso": "format:%Y-%m-%dT%H:%M:%SZ", "date": "date", "epoch": "epoch"}[since.format]
    first = f"|default:{since.first.strip()}" if since.first.strip() else ""
    return {since.param.strip(): f"{{$since|{step}{first}}}"}


_KINDS = {"text": ("STRING", "|join"), "html": ("STRING", "|html"), "number": ("DOUBLE", ""),
          "boolean": ("BOOL", ""), "time": ("STRING", "|format:%Y-%m-%dT%H:%M:%SZ")}


def _record(draft: DraftRecord, what: str, *, role: str, id_template: str, each: str) -> dict[str, Any]:
    name = _name(draft.type_name, f"{what} type name")
    id_path = _path(draft.id_path, f"{name}: id field")
    attributes: list[dict[str, str]] = []
    values: dict[str, str] = {}
    text: list[str] = []
    key = ""
    for field in draft.fields:
        if not field.name.strip() and not field.path.strip():
            continue
        attribute = _name(field.name, f"{name}: field name")
        path = _path(field.path, f"{name}: API field of {attribute}")
        type_, step = _KINDS[field.kind]
        template = f"{{{path}{step}}}"
        if field.searchable:
            text.append(template)
        if role == "child" and attribute.lower() in _CHUNK_ONLY:
            if not field.searchable:
                raise DraftError(f"{name}: {attribute} must be searchable; its text is kept in chunks.")
            continue
        if attribute.lower() in {a["name"].lower() for a in attributes}:
            raise DraftError(f"{name}: the field {attribute} is listed twice.")
        attributes.append({"name": attribute, "type": type_})
        values[attribute] = template
        if path == id_path and type_ == "STRING":
            key = attribute
    if not key:
        key = "record_id"
        if key in values:
            raise DraftError(f"{name}: record_id must hold the id field, or be renamed.")
        attributes.insert(0, {"name": key, "type": "STRING"})
        values[key] = f"{{{id_path}}}"
    if role == "root" and not text:
        raise DraftError(f"{name}: mark at least one field as searchable text.")
    record: dict[str, Any] = {
        "name": name, "role": role, "description": _plain(draft.description), "id_template": id_template,
        "key_attribute": key, "attributes": attributes, "has_text": bool(text),
        "map": {"each": each, "attributes": values, "text": text},
    }
    return record


def _links(draft: DraftRecord, owner: dict[str, Any], each: str, slug: str, entities: dict, edges: dict) -> None:
    root = owner["role"] == "root"
    for link in draft.links:
        target = _name(link.type_name, f"{owner['name']}: linked type")
        edge = _name(link.edge, f"{owner['name']}: name of the link to {target}")
        shared = shared_types().get(target)
        fields = [name for name in shared["fields"] if name != "parent"] if shared else ["id", "name"]
        paths = {
            name: _path(path, f"{edge}: {name} field")
            for name, path in link.paths.items() if name in fields and path.strip()
        }
        if shared:
            # The fields any link to this type gives, over all of them.
            entry = entities.setdefault(target, {"use": target, "fields": {}})
            entry["fields"].update({name: name for name in paths})
            try:
                expand_record({"use": target, "fields": paths}, slug)
            except ValueError as exc:
                raise DraftError(f"{edge}: {str(exc).split(': ', 1)[-1].replace(' in fields', '')}") from exc
        else:
            if "id" not in paths:
                raise DraftError(f"{edge}: give the field with the id of the {target}.")
            entities.setdefault(target, {
                "name": target, "role": "entity", "description": f"A {target} named by {owner['name']}.",
                "id_template": f"{slug}:{target.lower()}:{{id}}",
                "attributes": [{"name": "name"}],
                "map": {"attributes": {"name": "{name}"}, "omit_empty": ["name"]},
            })
        inner = _path(link.each, f"{edge}: list of {target}", required=False)
        if inner and each:
            items, source = f"{each}[].{inner}", {"record": owner["name"], "from": "{$outer}"}
        else:
            items, source = inner or each, {"ref": "root"} if root else {"record": owner["name"]}
        pair = (owner["name"], target)
        if edge in edges and (edges[edge]["source"], edges[edge]["target"]) != pair:
            raise DraftError(f"The link name {edge} is used for two different pairs; give each its own name.")
        edges.setdefault(edge, {
            "name": edge, "source": owner["name"], "target": target,
            "description": f"The {target} a {owner['name']} is linked to by {edge}.", "map": [],
        })["map"].append({
            "each": items, "source": source,
            "target": {"record": target, "values": {name: f"{{{path}}}" for name, path in paths.items()}},
        })


def _recognized(template: str, slug: str, type_name: str, key: str) -> dict[str, Any] | None:
    """How other connectors' text names a record: its web address."""
    template = template.strip()
    if not template:
        return None
    if not template.startswith("https://") or template.count("{id}") != 1 or set(_SLOT.findall(template)) != {"id"}:
        raise DraftError("Web address of a record must start with https:// and contain {id} once.")
    before, after = template.split("{id}")
    return {
        "id": f"{slug}:{type_name.lower()}:{{id}}",
        "patterns": [{"text": f"{re.escape(before)}(?P<id>[A-Za-z0-9_-]+){re.escape(after)}", "via": "url"}],
        "stub": {key: "{id}"},
        "describe": f"a link such as {before}123{after}",
    }


def _notes(draft: DraftRecord) -> str:
    notes = [f"{f.name.strip()} is {_plain(f.description)}" for f in draft.fields if f.name.strip() and _plain(f.description)]
    return ". ".join([_plain(draft.description).rstrip("."), *notes]).strip(". ") + "."


def build(raw: Any) -> dict[str, Any]:
    """The definition for a form. Raises DraftError with a readable reason."""
    try:
        draft = Draft.model_validate(raw)
    except ValidationError as exc:
        first = exc.errors()[0]
        raise DraftError(f"{'.'.join(str(part) for part in first['loc'])}: {first['msg']}") from exc
    label = _plain(_need(draft.name, "Connector name"))
    slug = connector_type(label)
    if not slug:
        raise DraftError("Connector name needs at least one letter or digit.")
    api = draft.api
    base_url = _need(api.base_url, "API address").rstrip("/")
    if not re.fullmatch(r"https://[^\s{}/?#]+(?:/[^\s{}?#]*)?", base_url):
        raise DraftError("API address must start with https://, for example https://api.example.com.")

    id_path = _path(draft.record.id_path, "Id field of a record")
    type_name = _name(draft.record.type_name, "Record type name")
    root = _record(draft.record, "Record", role="root", id_template=f"{slug}:{type_name.lower()}:{{{id_path}}}", each="")
    recognized = _recognized(draft.link_template, slug, type_name, root["key_attribute"])
    if recognized:
        root["recognized_by"] = recognized
        if "url" not in root["map"]["attributes"]:
            root["attributes"].append({"name": "url", "type": "STRING"})
            root["map"]["attributes"]["url"] = draft.link_template.strip().replace("{id}", f"{{{id_path}}}")
    records, entities, edges, calls = [root], {}, {}, {}
    _links(draft.record, root, "", slug, entities, edges)
    for index, child in enumerate(draft.children):
        child_name = _name(child.type_name, "Sub-record type name")
        if child.source == "inside":
            each = _path(child.inside_path, f"{child_name}: where the list is in the record")
        else:
            each = f"_children_{index}"
            calls[each] = {"path": _url_path(child.call_path, f"{child_name}: API path", "{$id}"), "workers": 4}
            if child.items.strip():
                calls[each]["items"] = _path(child.items, f"{child_name}: where the list is in the reply")
        child_id = _path(child.id_path, f"{child_name}: id field")
        record = _record(child, "Sub-record", role="child", each=each,
                         id_template=f"{slug}:{child_name.lower()}:{{$root.{id_path}}}:{{{child_id}}}")
        record["parent_edge"] = f"HAS_{child_name.upper()}"
        records.append(record)
        _links(child, record, each, slug, entities, edges)
    records.extend(entities.values())

    params = {p.name.strip(): _param(p) for p in api.params if p.name.strip()}
    listing: dict[str, Any] = {"path": _url_path(api.list_path, "API path that lists the records"),
                               "params": {**params, **_since(api.since)}}
    if api.items.strip():
        listing["items"] = _path(api.items, "Where the list is in the reply")
    paging = _paging(api, id_path)
    if paging:
        listing["paging"] = paging
    test_path = api.test_path.strip()
    test = {"path": _url_path(test_path, "Test path")} if test_path else {
        "path": listing["path"], "params": listing["params"]}

    connection, auth = {
        "none": ([], {"kind": "none"}),
        "bearer": ([("api_token", "API token", "secret")], {"kind": "bearer", "secret": "{$conn.api_token}"}),
        "basic": ([("username", "Username or email", "text"), ("api_token", "API key or password", "secret")],
                  {"kind": "basic_email_token", "username": "{$conn.username}", "secret": "{$conn.api_token}"}),
        "api_key": ([("api_token", "API key", "secret")],
                    {"kind": "api_key_header", "header": api.header.strip(), "secret": "{$conn.api_token}"}),
    }[api.auth]
    if api.auth == "api_key" and not re.fullmatch(r"[A-Za-z0-9-]+", api.header.strip()):
        raise DraftError("Header name for the API key is required, for example X-API-Key.")

    updated = _path(draft.updated_path, "Last-changed field", required=False)
    noun = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|_", " ", type_name).lower()
    about = _plain(draft.description)
    definition: dict[str, Any] = {
        "type": slug, "label": label, "file_key": f"{slug}_sources", "adapter": "rest", "store_secrets": False,
        "connection": [{"name": n, "label": l, "kind": k, "placeholder": l} for n, l, k in connection],
        "records": records, "edges": list(edges.values()),
        "checkpoint": {"field": updated or "_no_time"},
        "filters": [],
        "api": {"base_url": base_url, "auth": auth, "test": test, "list": listing, "key": f"{{{id_path}}}", "children": calls},
        "prompts": {
            "name": label, "record": f"{label} {noun}" if label.lower() not in noun else noun,
            "selected_by": [rf"\b{re.escape(label)}\b"],
            "record_words": list(dict.fromkeys(noun.split())),
            "called": [noun.split()[-1]],
            "records": about,
            "field_notes": {r["name"]: _notes(d) for r, d in zip(records, [draft.record, *draft.children])},
            "planner": [f"{r['name']} attributes: {{attributes:{r['name']}}}." for r in records if r.get("role") in ("root", "child")],
            "query": ["Return named scalar attributes, never a bare vertex.", "Edges, with their direction: {edges}."],
            "show": {type_name: [a["name"] for a in root["attributes"]
                                 if root["map"]["attributes"][a["name"]] not in root["map"]["text"]][:6]},
        },
        "ui": {"summary": about or f"Ingest {label} records into this graph.", "record_noun": "record",
               "record_noun_plural": "records", "id_placeholder": slug.replace("_", "-"), "name_placeholder": label},
        DRAFT_KEY: draft.model_dump(),
    }
    if updated:
        definition["filters"] = [{"name": "updated", "label": "Changed on or after", "path": updated,
                                  "op": "range", "value_kind": "date"}]
        definition["api"]["since_filter"] = "updated"
    return definition
