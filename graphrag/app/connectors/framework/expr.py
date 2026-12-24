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
values separated by commas, or ``@table`` for the keys of a lookup table).
Conditions joined by `` and `` must all hold.

A filter argument that is a variable (``get:$conn.field``) is replaced by
the variable's value.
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


def _last(value: Any, _arg: str = "") -> Any:
    if isinstance(value, (list, tuple)):
        return value[-1] if value else None
    return value


def _map(value: Any, arg: str) -> Any:
    """``map:false=internal,*=public``: replace a value; ``*`` is the rest.
    A list has each of its values replaced."""
    if isinstance(value, (list, tuple)):
        return [_map(item, arg) for item in value]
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


class _Zoned(datetime):
    """A time the ``tz`` filter moved to a zone; ``format`` keeps it there."""


def _tz(value: Any, arg: str = "") -> Any:
    """``tz:Europe/Berlin`` or ``tz:$tz``: the time in that zone (UTC when
    the zone is empty or unknown), for a query language that reads times in
    the account's zone."""
    when = _time(value)
    if when is None:
        return None
    zone: Any = timezone.utc
    if arg:
        try:
            from zoneinfo import ZoneInfo

            zone = ZoneInfo(arg)
        except Exception:
            zone = timezone.utc
    moved = when.astimezone(zone)
    return _Zoned(moved.year, moved.month, moved.day, moved.hour, moved.minute, moved.second, moved.microsecond, tzinfo=moved.tzinfo)


def _format(value: Any, arg: str) -> Any:
    """``format:%Y-%m-%d %H:%M``: a time as UTC text in that form (in its
    zone after ``tz``)."""
    when = _time(value)
    if when is None:
        return None
    if not isinstance(value, _Zoned):
        when = when.astimezone(timezone.utc)
    return when.strftime(arg or "%Y-%m-%dT%H:%M:%SZ")


def _millis(value: Any, _arg: str = "") -> Any:
    """Milliseconds since 1970 as a UTC time."""
    if value in (None, ""):
        return None
    try:
        return datetime.fromtimestamp(float(value) / 1000, tz=timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return value


def _get(value: Any, arg: str = "") -> Any:
    """``get:$conn.field``: the value at a path chosen by a setting."""
    return walk(value, arg) if arg and isinstance(value, dict) else None


def _prefix(value: Any, arg: str = "") -> Any:
    """``prefix:,``: the text with ``arg`` in front, or "" when empty."""
    text = as_text(value)
    return f"{arg}{text}" if text else ""


_ROW_FIELD = re.compile(r"<([^<>]+)>")
_ROW_PART = re.compile(r"\[([^\[\]]*)\]")


def _rows(value: Any, arg: str = "") -> list[str]:
    """``rows:<name>[ (release <releaseDate>)]``: one text per row of a
    list (or for one object). ``<path>`` is a field of the row; a part in
    ``[...]`` is left out when a field in it is empty. Empty rows are
    dropped."""
    rows = value if isinstance(value, (list, tuple)) else ([] if value in (None, "") else [value])

    def fill(part: str, row: Any) -> str | None:
        missing = False

        def field(match: re.Match) -> str:
            nonlocal missing
            text = as_text(walk(row, match.group(1).strip()) if isinstance(row, dict) else row).strip()
            if not text:
                missing = True
            return text

        text = _ROW_FIELD.sub(field, part)
        return None if missing else text

    found: list[str] = []
    for row in rows:
        text = _ROW_PART.sub(lambda match: fill(match.group(1), row) or "", arg)
        text = _ROW_FIELD.sub(lambda match: as_text(walk(row, match.group(1).strip()) if isinstance(row, dict) else row).strip(), text)
        if text.strip():
            found.append(text.strip())
    return found


def _pluck(value: Any, arg: str) -> Any:
    """``pluck:name``: the value at that path of each row of a list."""
    if not isinstance(value, (list, tuple)):
        return value
    return [walk(row, arg) for row in value if walk(row, arg) not in (None, "")]


def _quote(value: Any, _arg: str = "") -> Any:
    """Each value in double quotes, for a query language (CQL, JQL)."""
    def one(item: Any) -> str:
        return '"' + as_text(item).replace("\\", "\\\\").replace('"', '\\"') + '"'

    if isinstance(value, (list, tuple)):
        return [one(item) for item in value]
    return None if value in (None, "") else one(value)


def _after(value: Any, arg: str) -> Any:
    """``after:@``: the text after the last ``@`` ("" when there is none)."""
    text = as_text(value)
    return text.rpartition(arg)[2] if arg and arg in text else ""


def _before(value: Any, arg: str) -> Any:
    """``before:-``: the text before the last ``-`` ("" when there is none)."""
    text = as_text(value)
    return text.rpartition(arg)[0] if arg and arg in text else ""


def _find(value: Any, arg: str) -> list[dict[str, str]]:
    """``find:<regex>``: every match in the text, once each, in order, as
    its named groups (``{"key": "ABC-1"}``); a list of texts is searched as
    one. Used to find links (issue keys, ticket URLs) in text."""
    if isinstance(value, (list, tuple)):
        value = "\n".join(as_text(item) for item in value)
    pattern = _compiled(arg)
    found: list[dict[str, str]] = []
    seen: set[tuple] = set()
    for match in pattern.finditer(as_text(value)):
        groups = {name: text or "" for name, text in match.groupdict().items()} or {"match": match.group(0)}
        marker = tuple(sorted((name, text.casefold()) for name, text in groups.items()))
        if marker not in seen:
            seen.add(marker)
            found.append(groups)
    return found


_PATTERNS: dict[str, re.Pattern] = {}


def _compiled(pattern: str) -> re.Pattern:
    if pattern not in _PATTERNS:
        _PATTERNS[pattern] = re.compile(pattern, re.IGNORECASE)
    return _PATTERNS[pattern]


FILTERS: dict[str, Callable[..., Any]] = {
    "lower": lambda value, _arg="": as_text(value).lower() if value is not None else None,
    "upper": lambda value, _arg="": as_text(value).upper() if value is not None else None,
    "trim": lambda value, _arg="": as_text(value).strip() if value is not None else None,
    "text": lambda value, _arg="": as_text(value),
    "join": lambda value, arg=", ": _join(value, arg or ", "),
    "first": _first,
    "last": _last,
    "map": _map,
    "pairs": _pairs,
    "epoch": _epoch,
    "date": _date,
    "default": _default,
    "format": _format,
    "pluck": _pluck,
    "quote": _quote,
    "after": _after,
    "before": _before,
    "find": _find,
    "tz": _tz,
    "millis": _millis,
    "get": _get,
    "prefix": _prefix,
    "rows": _rows,
}


def _html(value: Any, _arg: str = "") -> Any:
    from .html_text import html_to_text

    return html_to_text(as_text(value)) if value not in (None, "") else ""


FILTERS["html"] = _html


def _adf(value: Any, _arg: str = "") -> Any:
    """Atlassian Document Format (or plain text) as markdown text."""
    from .adf_text import adf_to_markdown

    if value in (None, ""):
        return ""
    return adf_to_markdown(value) if isinstance(value, dict) else as_text(value)


FILTERS["adf"] = _adf


def _strip_logs(value: Any, arg: str = "") -> Any:
    """``strip_logs:2048``: text longer than that many characters loses
    its blocks of log output (stack traces, timestamped lines), which only
    add noise to search."""
    from .log_text import strip_log_output

    try:
        limit = int(arg) if arg else 0
    except ValueError:
        limit = 0
    return strip_log_output(as_text(value), limit) if value not in (None, "") else ""


FILTERS["strip_logs"] = _strip_logs


def register_filter(name: str, function: Callable[..., Any]) -> None:
    """Add a named transform (HTML to text, for example)."""
    FILTERS[name] = function


_VARIABLE_ARG = re.compile(r"^\$[A-Za-z_][A-Za-z0-9_.]*$")


def _placeholder(scope: Scope, body: str) -> Any:
    path, *steps = body.split("|")
    value = read(scope, path)
    for step in steps:
        name, _, arg = step.partition(":")
        name = name.strip()
        if _VARIABLE_ARG.match(arg):
            # ``get:$conn.field``: the argument is a variable's value.
            arg = as_text(read(scope, arg))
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
    return render_id_option(template, scope)[0]


def render_id_option(template: Any, scope: Scope) -> tuple[str, int]:
    """The id ``render_id`` gives and the index of the option it came from
    (-1 when none renders)."""
    options = template if isinstance(template, list) else [template]
    for index, option in enumerate(options):
        if all(_placeholder(scope, body) not in (None, "", []) for body in placeholders(option)):
            return render_text(option, scope), index
    return "", -1


def render_text(template: Any, scope: Scope) -> str:
    return as_text(render(template, scope))


def check(condition: str | None, scope: Scope) -> bool:
    if not condition:
        return True
    if " and " in condition:
        return all(check(part, scope) for part in condition.split(" and "))
    for operator in (" == ", " != ", " in "):
        if operator in condition:
            left, _, right = condition.partition(operator)
            value = render_text(left, scope)
            if operator == " in " and right.strip().startswith("@"):
                # Membership in a lookup table's keys, ignoring case.
                table = scope.lookups.get(right.strip()[1:]) or {}
                return value.casefold() in {str(key).casefold() for key in table}
            if operator == " in ":
                return value in {part.strip() for part in right.split(",")}
            other = render_text(right, scope)
            return (value == other) if operator == " == " else (value != other)
    return render(condition, scope) not in (None, "", [], False)


def expand(scope: Scope, each: str | list[str]) -> list[Scope]:
    """The items a mapping runs over.

    ``""`` is the current item; ``comments`` the list at that path;
    ``audits[].events[]`` every event of every audit, each with
    ``$outer`` set to its audit; a list of these, the items of each in
    turn; a template (``{$texts|find:...}``) the items of the list it gives.
    """
    if isinstance(each, list):
        return [item for part in each for item in expand(scope, part)]
    if each.startswith("{"):
        value = render(each, scope)
        items = value if isinstance(value, list) else ([] if value in (None, "") else [value])
        return [scope.child(item) for item in items]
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
