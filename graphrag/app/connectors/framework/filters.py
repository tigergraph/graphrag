"""Ingestion filters, declared in a connector's definition.

A source's ``scope`` holds one value per filter name:

- ``in``: a list of values, for example ``["open", "pending"]``.
- ``include_exclude``: ``{"values": [...], "mode": "include" | "exclude"}``.
- ``range``: ``{"after": "<ISO time>", "before": "<ISO time>"}``, either one
  optional.
- ``query``: text in the source's own query language.

The sync engine applies every filter to every record it would write, in the
main pass and on retries alike. Pushdown (putting a filter into the source's
own query) only saves work, and is the adapter's job.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .definition import ConnectorDefinition, FilterSpec


class FilterError(ValueError):
    pass


def parse_time(value: Any) -> datetime | None:
    """A timezone-aware datetime from an ISO string, a datetime or epoch
    seconds, else None."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        # Seconds since 1970, as some APIs send times.
        return datetime.fromtimestamp(value, tz=timezone.utc)
    else:
        text = str(value).strip()
        if not text:
            return None
        if len(text) == 10:  # a date only
            text = f"{text}T00:00:00"
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _clean_values(spec: FilterSpec, values: Any) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, list):
        raise FilterError(f"{spec.name}: a list of values is expected")
    cleaned: list[str] = []
    for value in values:
        text = " ".join(str(value or "").split())
        if not text:
            continue
        if spec.value_kind == "email":
            text = text.lower()
            if "@" not in text or " " in text:
                raise FilterError(f"{spec.name}: {value!r} is not an email")
        if spec.value_kind == "enum" and text not in spec.choices:
            raise FilterError(f"{spec.name}: {value!r} is not one of {spec.choices}")
        cleaned.append(text)
    return list(dict.fromkeys(cleaned))


def normalize_scope(definition: ConnectorDefinition, scope: dict | None) -> dict:
    """The scope with values checked and normalized; empty filters dropped."""
    scope = dict(scope or {})
    known = {spec.name for spec in definition.filters}
    unknown = sorted(set(scope) - known)
    if unknown:
        raise FilterError(f"unknown filter {unknown[0]!r}")
    normalized: dict = {}
    for spec in definition.filters:
        value = scope.get(spec.name)
        if value in (None, "", [], {}):
            continue
        if spec.op == "in":
            values = _clean_values(spec, value)
            if values:
                normalized[spec.name] = values
        elif spec.op == "include_exclude":
            if not isinstance(value, dict):
                raise FilterError(f"{spec.name}: expected values and mode")
            mode = value.get("mode", "exclude")
            if mode not in ("include", "exclude"):
                raise FilterError(f"{spec.name}: mode must be include or exclude")
            values = _clean_values(spec, value.get("values"))
            if values:
                normalized[spec.name] = {"values": values, "mode": mode}
        elif spec.op == "range":
            if not isinstance(value, dict):
                raise FilterError(f"{spec.name}: expected after and/or before")
            bounds = {}
            for key in ("after", "before"):
                try:
                    parsed = parse_time(value.get(key))
                except ValueError as exc:
                    raise FilterError(f"{spec.name}: {key} is not a date") from exc
                if parsed is not None:
                    bounds[key] = parsed.isoformat()
            if "after" in bounds and "before" in bounds and bounds["after"] > bounds["before"]:
                raise FilterError(f"{spec.name}: after is later than before")
            if bounds:
                normalized[spec.name] = bounds
        elif spec.op == "query":
            text = str(value).strip()
            if text:
                normalized[spec.name] = text
    return normalized


def missing_required(definition: ConnectorDefinition, scope: dict) -> list[str]:
    """Names of required filters that have no value."""
    return [spec.name for spec in definition.filters if spec.required and not scope.get(spec.name)]


def get_path(record: Any, path: str) -> Any:
    """``a.b.c`` read from nested dicts; None when a step is missing."""
    value = record
    for step in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(step)
    return value


def _as_strings(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(item).casefold() for item in value if item is not None]
    return [str(value).casefold()]


class Filters:
    """The filters of one source, ready to test records.

    ``resolved`` maps a ``resolve`` filter's name to the ids its values
    stand for, looked up once per run by the adapter. A value that matched
    nothing leaves the set short: "include" then keeps nothing for it, and
    "exclude" drops nothing.
    """

    def __init__(
        self,
        definition: ConnectorDefinition,
        scope: dict,
        resolved: dict[str, set[str]] | None = None,
    ):
        self.definition = definition
        self.scope = normalize_scope(definition, scope)
        self.resolved = {name: {str(v).casefold() for v in ids} for name, ids in (resolved or {}).items()}

    def matches(self, record: dict) -> bool:
        for spec in self.definition.filters:
            value = self.scope.get(spec.name)
            if value is None or spec.op == "query":
                continue
            if not self._passes(spec, value, record):
                return False
        return True

    def _passes(self, spec: FilterSpec, value: Any, record: dict) -> bool:
        actual = get_path(record, spec.path)
        if spec.op == "in":
            wanted = {item.casefold() for item in value}
            return any(item in wanted for item in _as_strings(actual))
        if spec.op == "include_exclude":
            if spec.resolve:
                wanted = self.resolved.get(spec.name, set())
            else:
                wanted = {item.casefold() for item in value["values"]}
            hit = any(item in wanted for item in _as_strings(actual))
            return hit if value["mode"] == "include" else not hit
        if spec.op == "range":
            when = parse_time(actual)
            if when is None:
                return False
            after = parse_time(value.get("after"))
            before = parse_time(value.get("before"))
            if after is not None and when < after:
                return False
            if before is not None and when >= before:
                return False
            return True
        return True

    def pushdown(self) -> dict[str, Any]:
        """The set filters the adapter may put into the source's query."""
        return {
            spec.name: self.scope[spec.name]
            for spec in self.definition.filters
            if spec.pushdown and spec.name in self.scope
        }

    def to_resolve(self) -> dict[str, list[str]]:
        """Values of ``resolve`` filters, for the adapter to look up."""
        return {
            spec.name: list(self.scope[spec.name]["values"])
            for spec in self.definition.filters
            if spec.resolve and spec.name in self.scope
        }
