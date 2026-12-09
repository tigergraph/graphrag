# Copyright (c) 2024-2026 TigerGraph, Inc.
#
# This program may be redistributed and/or modified under the terms of the GNU
# Affero General Public License as published by the Free Software Foundation,
# either version 3 of the License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful, but WITHOUT
# ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS
# FOR A PARTICULAR PURPOSE. See the GNU Affero General Public License for more
# details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

"""Refuse a generated GSQL query body unless it only reads.

A generated query runs with the signed-in user's connection, which may be
allowed to write, and TigerGraph's own query check does not flag a write. So
every body is checked here before it is checked by TigerGraph or run.

The check fails closed: a body passes only when every statement, call and
assignment in it is a form known to read. Each refusal is one sentence the
model can act on.
"""

import re
import unicodedata
from dataclasses import dataclass
from typing import List, Optional

MAX_BODY_CHARS = 20_000
MAX_WHILE_ROUNDS = 10

_TOKEN = re.compile(
    r"(?P<space>[ \t\n]+)"
    r"|(?P<accum>@@?[A-Za-z_]\w*)"
    r"|(?P<word>[A-Za-z_]\w*)"
    r"|(?P<number>\d+(?:\.\d*)?(?:[eE][+-]?\d+)?)"
    r'|(?P<string>"")'
    r"|(?P<op>==|!=|<>|<=|>=|\+=|-=|->|&&|\|\||[-+*/%<>=!(){}\[\],;.:|&?^])"
)
_OPEN = {"(": ")", "[": "]", "{": "}"}
_CLOSE = set(_OPEN.values())

# Words that change data, the schema or the catalog, or write to a file.
_WRITE_WORDS = frozenset({
    "insert", "update", "delete", "upsert", "create", "drop", "alter",
    "install", "run", "use", "grant", "revoke", "load", "loading", "import",
    "export", "truncate", "file", "to_csv", "interpret", "query", "setattr",
})
# Characters that are refused outright: they can hide the end of a string or
# a comment from this check.
_REFUSED_CHARS = "'\\`"

_ACCUM_TYPES = frozenset({
    "sumaccum", "minaccum", "maxaccum", "avgaccum", "andaccum", "oraccum",
    "bitwiseandaccum", "bitwiseoraccum", "listaccum", "setaccum", "bagaccum",
    "mapaccum", "arrayaccum", "heapaccum", "groupbyaccum",
})
_TYPE_WORDS = frozenset({
    "int", "uint", "float", "double", "bool", "string", "datetime", "vertex",
    "edge", "set", "bag", "list", "map", "typedef", "tuple",
})
_CLAUSE_WORDS = frozenset({
    "select", "from", "where", "accum", "post", "having", "group", "order",
    "by", "limit", "and", "or", "not", "in", "if", "then", "else", "when",
    "case", "end", "print", "distinct", "as", "into", "union", "intersect",
    "minus", "foreach", "while", "do", "is", "null", "true", "false", "any",
    "asc", "desc", "like", "between", "sample",
})
# Built-in functions that only compute a value.
_FUNCTIONS = frozenset({
    "count", "sum", "avg", "min", "max", "abs", "sqrt", "pow", "exp", "log",
    "log2", "log10", "floor", "ceil", "round", "float_to_int", "to_string",
    "to_int", "to_float", "str_to_int", "lower", "upper", "trim", "ltrim",
    "rtrim", "length", "substr", "find", "instr", "replace", "coalesce",
    "to_datetime", "now", "year", "month", "day", "hour", "minute", "second",
    "datetime_add", "datetime_sub", "datetime_diff", "datetime_format",
    "datetime_to_epoch", "epoch_to_datetime", "to_vertex", "to_vertex_set",
    "getvid", "isempty",
})
# Methods on accumulators, sets and vertices that only read (or change an
# accumulator, which lives only for the query).
_READ_METHODS = frozenset({
    "size", "get", "contains", "containskey", "top", "pop", "clear", "remove",
    "removeall", "outdegree", "neighbors", "neighborattribute",
    "edgeattribute", "getattr", "isdirected", "type", "filter",
})
_STATEMENT_STARTS = frozenset({"print", "select", "continue", "break"}) | _TYPE_WORDS | _ACCUM_TYPES
# Words that end the value of an assignment inside a clause.
_VALUE_ENDS = frozenset({
    "end", "else", "when", "accum", "post", "having", "order", "limit",
    "from", "where",
})

TOO_LONG = "the query is too long to check; write a shorter one"
REFUSED_CHAR = ("the character {found!r} is not allowed; write strings in double quotes "
                "with no backslash")
UNKNOWN_CHAR = "the character {found!r} is not GSQL this check can follow"
UNCLOSED = "a string or a comment is never closed"
UNBALANCED = "the brackets do not balance"
WRITE_WORD = "{word} changes data, the schema or the catalog; the query may only read"
ATTRIBUTE_CHANGE = ("{target} = ... changes an attribute; the query may only read: compare "
                    "with == and keep results in accumulators")
UNKNOWN_CALL = "{name}(...) is not a built-in function known to only read"
LOG_WRITES = "LOG(...) writes to the server log; log(x) with one number is the logarithm"
UNBOUNDED_WHILE = ("a WHILE loop needs LIMIT n before DO, with n from 1 to "
                   f"{MAX_WHILE_ROUNDS}, so it cannot run long")
RANGE_LOOP = "a FOREACH over a RANGE can run long; loop over a collection instead"
NESTED_LOOP = "a loop inside another loop can run long; use one loop"
GROWS = "{name} is added to itself and can grow without end"
CHANGES_WALKED = "{name} changes inside the FOREACH that walks it"
UNEVEN_BLOCKS = "an END closes no IF, CASE, FOREACH or WHILE"
UNKNOWN_STATEMENT = "a statement starting with {start} is not a form known to only read"


@dataclass(frozen=True)
class _Tok:
    kind: str
    text: str

    @property
    def low(self) -> str:
        return self.text.lower()


def _odd_char(ch: str) -> bool:
    """Whether a character could end a comment for the server and not here."""
    return ch not in " \t\n" and unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp", "Zs")


def _blank_strings_and_comments(body: str) -> Optional[str]:
    """``body`` with each string emptied and each comment replaced by a
    space; None when a string or a block comment never closes."""
    out, i, n = [], 0, len(body)
    while i < n:
        ch, two = body[i], body[i:i + 2]
        if ch == '"':
            close = body.find('"', i + 1)
            if close < 0:
                return None
            out.append('""')
            i = close + 1
        elif two == "/*":
            close = body.find("*/", i + 2)
            if close < 0:
                return None
            out.append(" ")
            i = close + 2
        elif two == "//" or ch == "#":
            close = body.find("\n", i)
            i = n if close < 0 else close
            out.append(" ")
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _tokenize(text: str):
    """The tokens of ``text``, or the first character that is not GSQL."""
    toks, i = [], 0
    while i < len(text):
        m = _TOKEN.match(text, i)
        if m is None:
            return text[i]
        if m.lastgroup != "space":
            toks.append(_Tok(m.lastgroup, m.group()))
        i = m.end()
    return toks


def _balanced(toks: List[_Tok]) -> bool:
    stack = []
    for t in toks:
        if t.kind != "op":
            continue
        if t.text in _OPEN:
            stack.append(_OPEN[t.text])
        elif t.text in _CLOSE and (not stack or stack.pop() != t.text):
            return False
    return not stack


def _at(toks: List[_Tok], i: int) -> str:
    return toks[i].text if 0 <= i < len(toks) else ""


def _is_schema_name(toks: List[_Tok], i: int) -> bool:
    """Whether the word at ``i`` names a type, an alias or an attribute
    rather than being a keyword: ``Type:alias``, ``alias.attr``,
    ``-(Edge>:e)-``, ``-(<Edge)-`` or ``<Type>``."""
    before, after = _at(toks, i - 1), _at(toks, i + 1)
    if after in (":", ".") or before == ":":
        return True
    if before == "." and after != "(":
        return True
    if before == "(" and _at(toks, i - 2) == "-":       # -(Edge ...
        return True
    if before == "<" and _at(toks, i - 2) == "(" and _at(toks, i - 3) == "-":  # -(<Edge
        return True
    return before == "<" and after == ">"


def _declares_any_set(toks: List[_Tok], i: int) -> bool:
    """``Name (ANY) = ...``: a vertex set that can hold any vertex type."""
    shape = [_at(toks, i + k).lower() for k in (1, 2, 3, 4)]
    return shape == ["(", "any", ")", "="]


def _while_is_bounded(toks: List[_Tok], i: int) -> bool:
    depth = 0
    for j in range(i + 1, len(toks)):
        t = toks[j].text
        if t in _OPEN:
            depth += 1
        elif t in _CLOSE:
            depth -= 1
        elif depth == 0 and toks[j].low == "do":
            n = _at(toks, j - 1)
            return _at(toks, j - 2).lower() == "limit" and n.isdigit() and 0 < int(n) <= MAX_WHILE_ROUNDS
    return False


def _word_reasons(toks: List[_Tok]) -> Optional[str]:
    for i, t in enumerate(toks):
        if t.kind != "word":
            continue
        if t.low == "setattr":
            return WRITE_WORD.format(word=t.text)
        if _is_schema_name(toks, i):
            continue
        if t.low in _WRITE_WORDS:
            return WRITE_WORD.format(word=t.text.upper())
        if t.low == "while" and not _while_is_bounded(toks, i):
            return UNBOUNDED_WHILE
        if t.low == "range" and _at(toks, i + 1) == "[":
            return RANGE_LOOP
    return None


def _attribute_reasons(toks: List[_Tok]) -> Optional[str]:
    for i in range(1, len(toks) - 1):
        if toks[i - 1].text == "." and toks[i].kind == "word" and _at(toks, i + 1) in ("=", "+=", "-="):
            return ATTRIBUTE_CHANGE.format(target=f"{_at(toks, i - 2)}.{toks[i].text}")
    return None


def _tuple_names(toks: List[_Tok]) -> set:
    names = set()
    for i, t in enumerate(toks):
        if t.low == "typedef" and _at(toks, i + 1).lower() == "tuple":
            depth = 0
            for j in range(i + 2, len(toks)):
                if toks[j].text == "<":
                    depth += 1
                elif toks[j].text == ">":
                    depth -= 1
                elif depth == 0 and toks[j].kind == "word":
                    names.add(toks[j].low)
                    break
    return names


def _logs_to_server(toks: List[_Tok], i: int) -> bool:
    """Whether ``log(`` at ``i`` is the logging form (a flag first, or more
    than one argument) rather than the logarithm."""
    depth = 0
    for j in range(i + 1, len(toks)):
        t = toks[j]
        if t.text == "(":
            depth += 1
            if depth == 1 and _at(toks, j + 1).lower() in ("true", "false"):
                return True
        elif t.text == ")":
            depth -= 1
            if depth == 0:
                return False
        elif depth == 1 and t.text == ",":
            return True
    return False


def _call_reasons(toks: List[_Tok]) -> Optional[str]:
    known = _FUNCTIONS | _CLAUSE_WORDS | _TYPE_WORDS | _ACCUM_TYPES | _tuple_names(toks)
    for i, t in enumerate(toks):
        if t.kind != "word" or _at(toks, i + 1) != "(":
            continue
        if _declares_any_set(toks, i):
            continue
        allowed = _READ_METHODS if _at(toks, i - 1) == "." else known
        if t.low not in allowed:
            return UNKNOWN_CALL.format(name=t.text)
        if t.low == "log" and _logs_to_server(toks, i):
            return LOG_WRITES
    return None


def _owner(toks: List[_Tok], i: int) -> str:
    """The alias a vertex accumulator at ``i`` hangs on, or ''."""
    return toks[i - 2].low if i >= 2 and toks[i - 1].text == "." else ""


def _value_holds(toks: List[_Tok], i: int) -> bool:
    """Whether the value assigned to the accumulator at ``i`` reads that
    same accumulator (on the same vertex alias)."""
    name, owner, depth = toks[i].low, _owner(toks, i), 0
    for j in range(i + 2, len(toks)):
        t = toks[j]
        if t.text in _OPEN:
            depth += 1
        elif t.text in _CLOSE:
            depth -= 1
            if depth < 0:
                return False
        elif t.text == ";" or (t.text == "," and depth == 0) or (t.kind == "word" and t.low in _VALUE_ENDS):
            return False
        elif t.kind == "accum" and t.low == name and _owner(toks, j) == owner:
            return True
    return False


def _loop_reasons(toks: List[_Tok]) -> Optional[str]:
    """Nested loops, a collection changed while it is walked, and an
    accumulator added to itself are refused; one FOREACH over a collection
    and one bounded WHILE are allowed."""
    blocks: List[str] = []   # "" for IF/CASE, "while", or the walked accumulator ("*" when unknown)
    for i, t in enumerate(toks):
        in_loop = any(b for b in blocks)
        if t.kind == "accum" and _at(toks, i + 1) in ("=", "+=", "-="):
            walked = [b for b in blocks if b.startswith("@")]
            if t.low in walked:
                return CHANGES_WALKED.format(name=t.text)
            every_time = _at(toks, i + 1) == "+=" or (in_loop and t.text.startswith("@@"))
            if every_time and _value_holds(toks, i):
                return GROWS.format(name=t.text)
        if t.kind != "word" or _is_schema_name(toks, i):
            continue
        if t.low == "end":
            if not blocks:
                return UNEVEN_BLOCKS
            blocks.pop()
        elif t.low in ("foreach", "while"):
            if in_loop:
                return NESTED_LOOP
            if t.low == "while":
                blocks.append("while")
            else:
                walked = "*"
                for j in range(i + 1, len(toks)):
                    if toks[j].low == "do":
                        break
                    if toks[j].kind == "accum":
                        walked = toks[j].low
                        break
                blocks.append(walked)
        elif t.low == "case" or (t.low == "if" and _at(toks, i - 1).lower() != "else"):
            blocks.append("")
    return None


def _statements(toks: List[_Tok]) -> List[List[_Tok]]:
    out, depth = [[]], 0
    for t in toks:
        if t.text in _OPEN:
            depth += 1
        elif t.text in _CLOSE:
            depth -= 1
        if t.text == ";" and depth == 0:
            out.append([])
        else:
            out[-1].append(t)
    return out


def _without_block_words(stmt: List[_Tok]) -> List[_Tok]:
    """A statement without the IF ... THEN, ELSE, END, CASE, WHEN ... THEN,
    FOREACH ... DO and WHILE ... DO words that lead it."""
    rest = stmt
    while rest:
        head = rest[0].low
        if head in ("end", "else", "case"):
            rest = rest[1:]
            continue
        closer = {"if": "then", "when": "then", "foreach": "do", "while": "do"}.get(head)
        if closer is None:
            break
        at = next((k for k, t in enumerate(rest) if t.low == closer), None)
        if at is None:
            break
        rest = rest[at + 1:]
    return rest


def _statement_reasons(toks: List[_Tok]) -> Optional[str]:
    for stmt in _statements(toks):
        rest = _without_block_words(stmt)
        if not rest:
            continue
        first, second = rest[0], _at(rest, 1)
        if first.kind in ("accum", "word") and second in ("=", "+=", "-="):
            continue          # S = SELECT ..., @@total += ..., n = 0
        if first.kind == "word" and _declares_any_set(rest, 0):
            continue
        if first.kind == "word" and first.low in _STATEMENT_STARTS:
            continue
        return UNKNOWN_STATEMENT.format(start=first.text)
    return None


def write_check(body: str) -> List[str]:
    """Why ``body`` (the statements inside a query's braces) may not be
    checked or run. An empty list means it only reads."""
    body = body or ""
    if len(body) > MAX_BODY_CHARS:
        return [TOO_LONG]
    bad = next((ch for ch in body if ch in _REFUSED_CHARS or _odd_char(ch)), None)
    if bad is not None:
        return [REFUSED_CHAR.format(found=bad)]
    blanked = _blank_strings_and_comments(body)
    if blanked is None:
        return [UNCLOSED]
    toks = _tokenize(blanked)
    if isinstance(toks, str):
        return [UNKNOWN_CHAR.format(found=toks)]
    if not _balanced(toks):
        return [UNBALANCED]
    reasons = []
    for check in (_word_reasons, _attribute_reasons, _call_reasons, _loop_reasons, _statement_reasons):
        found = check(toks)
        if found and found not in reasons:
            reasons.append(found)
    return reasons
