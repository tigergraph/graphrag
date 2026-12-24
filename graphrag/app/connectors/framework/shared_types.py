"""Vertex types connectors share, used in a definition by name.

    {"use": "Person", "fields": {"email": "mail", "name": "full_name"}}

``fields`` says where the source keeps each value in the object that
describes the person; without it the fields are expected under their own
names. The entry becomes an ordinary record, so the same person read by two
connectors is one vertex. The types are data: see ``shared_types.json``.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

_FILE = Path(__file__).with_name("shared_types.json")
_SETTINGS = ("use", "fields", "description", "each", "where")
_SLOT = re.compile(r"<(\w+)>")


@lru_cache(maxsize=1)
def shared_types() -> dict[str, dict[str, Any]]:
    return json.loads(_FILE.read_text(encoding="utf-8"))


def view() -> list[dict[str, Any]]:
    """The shared types and their fields, for the UI."""
    return [
        {"name": name, "description": spec["description"],
         "fields": [{"name": field, "label": label} for field, label in spec["fields"].items() if field != "parent"]}
        for name, spec in shared_types().items()
    ]


def _path(value: Any) -> str:
    text = str(value or "").strip()
    return text[1:-1].strip() if text.startswith("{") and text.endswith("}") else text


def expand_record(entry: dict[str, Any], connector_type: str, root_key: str = "id") -> dict[str, Any]:
    """The record a ``use`` entry stands for."""
    name = entry["use"]
    spec = shared_types().get(name)
    if spec is None:
        raise ValueError(f"records: there is no shared type {name!r}; use one of: {', '.join(shared_types())}")
    unknown = [key for key in entry if key not in _SETTINGS]
    if unknown:
        raise ValueError(f"records.{name}: unknown setting {unknown[0]!r}; with 'use', only {', '.join(_SETTINGS)} can be set")
    given = entry.get("fields")
    if given is not None and not isinstance(given, dict):
        raise ValueError(f"records.{name}: fields must be an object such as {{\"id\": \"user_id\"}}")
    wrong = [field for field in given or {} if field not in spec["fields"]]
    if wrong:
        raise ValueError(f"records.{name}: unknown field {wrong[0]!r}; use one of: {', '.join(spec['fields'])}")
    paths = {field: _path(path) for field, path in (given if given is not None else {f: f for f in spec["fields"] if f != "parent"}).items()}
    if "parent" in spec["fields"]:
        paths.setdefault("parent", f"$root.{root_key}")
    values = {**{field: path for field, path in paths.items() if path}, "type": connector_type}

    def fill(template: str) -> str | None:
        slots = _SLOT.findall(template)
        return _SLOT.sub(lambda match: values[match[1]], template) if all(slot in values for slot in slots) else None

    ids = [filled for filled in map(fill, spec["id_template"]) if filled]
    if not ids:
        identifying = dict.fromkeys(slot for template in spec["id_template"] for slot in _SLOT.findall(template) if slot != "type")
        raise ValueError(f"records.{name}: give {' or '.join(identifying)} in fields, to tell one {name} from another")
    attributes = {
        attribute: next((filled for filled in map(fill, options) if filled), None)
        for attribute, options in spec["attributes"].items()
    }
    record_map: dict[str, Any] = {
        "attributes": {attribute: template for attribute, template in attributes.items() if template},
        "omit_empty": list(attributes),
    }
    record_map.update({key: entry[key] for key in ("each", "where") if key in entry})
    return {
        "name": name, "role": "entity", "description": entry.get("description") or spec["description"],
        "id_template": ids, "attributes": [{"name": attribute} for attribute in attributes], "map": record_map,
    }


def expand(raw: dict[str, Any]) -> dict[str, Any]:
    """A definition with every ``use`` entry of its records replaced."""
    records = raw.get("records")
    if not isinstance(records, list) or not any(isinstance(record, dict) and "use" in record for record in records):
        return raw
    api = raw.get("api")
    key = _path(api.get("key")) if isinstance(api, dict) else ""
    root_key = key if re.fullmatch(r"[\w.]+", key or "") else "id"
    connector_type = str(raw.get("type") or "")
    return {**raw, "records": [
        expand_record(record, connector_type, root_key) if isinstance(record, dict) and "use" in record else record
        for record in records
    ]}
