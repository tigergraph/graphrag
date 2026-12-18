"""The small template language connector definitions use.

A template is text with ``{...}`` placeholders, for example
``"zendesk:{$conn.subdomain}:ticket:{id}"``. A template that is one
placeholder and nothing else gives the raw value (a list stays a list);
otherwise each placeholder is turned into text, and a missing value into "".

Inside a placeholder:

- ``a.b.c`` reads the current item (a ticket, a comment).
- ``$name.x`` reads a variable: ``$root`` is the record a child belongs to,
  ``$outer`` the item around the current one in a nested list,
  ``$conn`` the source's connection fields; a call adds its own
  (``$id``, ``$ids``, ``$value``, ``$since``).
- ``@table[path].x`` looks up the row of a lookup table (users, groups) by
  the value at ``path``. A key with no row gives ``{"id": key}``, so a
  record still gets an id.
- ``|filter`` and ``|filter:arg`` change the value; see ``FILTERS``.

A condition (``where``) is a template that is true when it is not empty,
or two templates joined by `` == ``, `` != `` or `` in `` (a list of
values separated by commas).
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

_PLACEHOLDER = re.compile(r"\{([^{}]+)\}")
_LOOKUP = re.compile(r"^@([A-Za-z_][A-Za-z0-9_]*)\[([^\]]+)\](?:\.(.*))?$")


class Scope:
    """What a template can read: the current item, variables and lookups."""

    def __init__(
        self,
        item: Any = None,
        variables: Mapping[str, Any] | None = None,
        lookups: Mapping[str, Mapping[str, Any]] | None = None,
    ):
        self.item = item
        self.variables = dict(variables or {})
        self.lookups = lookups or {}

    def child(self, item: Any, **variables: Any) -> "Scope":
        merged = dict(self.variables)
        merged.update(variables)
        return Scope(item, merged, self.lookups)


def walk(value: Any, path: str) -> Any:
    """``a.b.c`` read from nested dicts; ``a[]`` keeps a list as it is."""
    if not path:
        return value
    for step in path.split("."):
        if step.endswith("[]"):
            step = step[:-2]
        if isinstance(value, dict):
            value = value.get(step)
        else:
            return None
    return value


def read(scope: Scope, path: str) -> Any:
    path = path.strip()
    if path.startswith("@"):
        match = _LOOKUP.match(path)
        if not match:
            raise ValueError(f"bad lookup {path!r}")
        table, key_path, rest = match.groups()
        key = read(scope, key_path)
        if key is None or key == "":
            return None
        rows = scope.lookups.get(table) or {}
        row = rows.get(str(key))
        if row is None:
            row = {"id": key}
        return walk(row, rest or "")
    if path.startswith("$"):
        name, _, rest = path[1:].partition(".")
        return walk(scope.variables.get(name), rest)
    if path.startswith("'") and path.endswith("'") and len(path) >= 2:
        return path[1:-1]
    return walk(scope.item, path)


def as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _join(value: Any, sep: str = ", ") -> str:
    if isinstance(value, (list, tuple)):
        return sep.join(as_text(item) for item in value if item not in (None, "", False))
    return as_text(value)


def _first(value: Any, _arg: str = "") -> Any:
    if isinstance(value, (list, tuple)):
        return value[0] if value else None
    return value


def _map(value: Any, arg: str) -> Any:
    """``map:false=internal,*=public``: replace a value; ``*`` is the rest."""
    table: dict[str, str] = {}
    for pair in arg.split(","):
        key, _, mapped = pair.partition("=")
        table[key.strip()] = mapped.strip()
    text = as_text(value)
    if text in table:
        return table[text]
    if "*" in table:
        return table["*"]
    return value


def _pairs(value: Any, arg: str) -> str:
    """``pairs:name/id,value``: "name: value" for each row with a value."""
    label_keys, _, value_key = arg.partition(",")
    labels = [key for key in label_keys.split("/") if key]
    parts: list[str] = []
    for row in value or []:
        if not isinstance(row, dict):
            continue
        item = row.get(value_key or "value")
        if item in (None, "", []):
            continue
        label = next((row.get(key) for key in labels if row.get(key) not in (None, "")), "")
        parts.append(f"{as_text(label)}: {as_text(item)}")
    return ", ".join(parts)


def _time(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    else:
        text = str(value).strip()
        if len(text) == 10:
            text += "T00:00:00"
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _epoch(value: Any, _arg: str = "") -> Any:
    when = _time(value)
    return None if when is None else max(1, int(when.timestamp()))


def _date(value: Any, _arg: str = "") -> Any:
    when = _time(value)
    return None if when is None else when.date().isoformat()


def _default(value: Any, arg: str) -> Any:
    return arg if value in (None, "", []) else value


FILTERS: dict[str, Callable[..., Any]] = {
    "lower": lambda value, _arg="": as_text(value).lower() if value is not None else None,
    "upper": lambda value, _arg="": as_text(value).upper() if value is not None else None,
    "trim": lambda value, _arg="": as_text(value).strip() if value is not None else None,
    "text": lambda value, _arg="": as_text(value),
    "join": lambda value, arg=", ": _join(value, arg or ", "),
    "first": _first,
    "map": _map,
    "pairs": _pairs,
    "epoch": _epoch,
    "date": _date,
    "default": _default,
}


def register_filter(name: str, function: Callable[..., Any]) -> None:
    """Add a named transform (HTML to text, for example)."""
    FILTERS[name] = function


def _placeholder(scope: Scope, body: str) -> Any:
    path, *steps = body.split("|")
    value = read(scope, path)
    for step in steps:
        name, _, arg = step.partition(":")
        name = name.strip()
        function = FILTERS.get(name)
        if function is None:
            raise ValueError(f"unknown filter {name!r}")
        value = function(value, arg) if arg else function(value)
    return value


def render(template: Any, scope: Scope) -> Any:
    """The value of a template; a list of templates gives the first that is
    not empty."""
    if isinstance(template, list):
        for option in template:
            value = render(option, scope)
            if value not in (None, "", []):
                return value
        return ""
    if not isinstance(template, str):
        return template
    whole = _PLACEHOLDER.fullmatch(template)
    if whole:
        return _placeholder(scope, whole.group(1))
    return _PLACEHOLDER.sub(lambda match: as_text(_placeholder(scope, match.group(1))), template)


def render_tree(value: Any, scope: Scope) -> Any:
    """Every string of a dict or list rendered as a template (request
    parameters and bodies); a list here is a list, not alternatives."""
    if isinstance(value, dict):
        return {key: render_tree(item, scope) for key, item in value.items()}
    if isinstance(value, list):
        return [render_tree(item, scope) for item in value]
    return render(value, scope)


def render_id(template: Any, scope: Scope) -> str:
    """A vertex id: the first template whose placeholders are all set.

    ``["person:{email|lower}", "zendesk:{$conn.subdomain}:user:{id}"]``
    gives the email id when the email is known, else the account id.
    """
    options = template if isinstance(template, list) else [template]
    for option in options:
        if all(_placeholder(scope, body) not in (None, "", []) for body in placeholders(option)):
            return render_text(option, scope)
    return ""


def render_text(template: Any, scope: Scope) -> str:
    return as_text(render(template, scope))


def check(condition: str | None, scope: Scope) -> bool:
    if not condition:
        return True
    for operator in (" == ", " != ", " in "):
        if operator in condition:
            left, _, right = condition.partition(operator)
            value = render_text(left, scope)
            if operator == " in ":
                return value in {part.strip() for part in right.split(",")}
            other = render_text(right, scope)
            return (value == other) if operator == " == " else (value != other)
    return render(condition, scope) not in (None, "", [], False)


def expand(scope: Scope, each: str) -> list[Scope]:
    """The items a mapping runs over.

    ``""`` is the current item; ``comments`` the list at that path;
    ``audits[].events[]`` every event of every audit, each with
    ``$outer`` set to its audit.
    """
    if not each:
        return [scope]
    steps = each.split("[].")
    current = [scope]
    for index, step in enumerate(steps):
        step = step[:-2] if step.endswith("[]") else step
        found: list[Scope] = []
        for item_scope in current:
            items = read(item_scope, step)
            if not isinstance(items, list):
                continue
            for item in items:
                if index == 0:
                    found.append(item_scope.child(item))
                else:
                    found.append(item_scope.child(item, outer=item_scope.item))
        current = found
    return current


def placeholders(template: Any) -> list[str]:
    """The placeholder bodies of a template (or list of templates)."""
    if isinstance(template, list):
        return [body for option in template for body in placeholders(option)]
    if not isinstance(template, str):
        return []
    return _PLACEHOLDER.findall(template)
