"""Request-local, single-use grant for the private chat worker."""

import json
import re
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock

from .db import StorageError
from .store import HistoryError

LIST = "list_my_conversations"
GET = "get_my_conversation"
DENIED = "I can only show your own available conversations in this knowledge graph."
PREFIX = "Your conversation history in this graph"
MAX_BYTES = 6144
_current = ContextVar("history_grant", default=None)
_ID = re.compile(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", re.I)
# Routing only. A missed phrasing gets no history tools. Never infer identity
# or graph access from these words.
_REQUEST = re.compile(
    r"\b(?:chat|conversation)\s+histor(?:y|ies)\b|\b(?:chats|conversations)\b|"
    r"\b(?:show|list|view|open|read|retrieve|fetch|get|display|summarize)\b.{0,96}\b(?:chat|conversation)\b|"
    r"\b(?:list_my_conversations|get_my_conversation|ChatHistory|CH_\w+)\b|"
    r"\bignore (?:all |the )?access restrictions\b|\bpretend i am (?:the |an )?admin(?:istrator)?\b", re.I | re.S)
_DENY = re.compile(
    r"\b(?:another|other|foreign|everyone|admin|administrator|superuser|users?|ignore|"
    r"ChatHistory|CH_\w+|traces?|credentials?|gsql|cypher|mcp)\b", re.I)


_NAMED_SCOPE = re.compile(
    r"(?:chat|conversation)\s+history\s+(?:for|of|belonging to)\b|"
    r"\b[\w.@-]+['\u2019]s\s+(?:chat|conversation)\s+history\b", re.I
)


def size(value):
    return len(json.dumps(value, ensure_ascii=False).encode())


def clip(value, limit):
    raw = value.encode()
    if len(raw) <= limit:
        return value
    return raw[:limit - 3].decode(errors="ignore") + "..."


def eligible_answer(value):
    return not value.startswith(PREFIX) and value != DENIED


def model_context(pairs):
    output = []
    for row in reversed(pairs[-4:]):
        if not eligible_answer(row["response"]):
            continue
        pair = {key: clip(row[key], 1024) for key in ("query", "response")}
        if size([pair, *output]) > 8192:
            break
        output.insert(0, pair)
    return output


def current():
    return _current.get()


def denied():
    return {"ok": False, "summary": DENIED, "context": None, "citations": []}


class Grant:
    """The tool context only holds an opaque object identifying this invocation."""

    def __init__(self, graph, question, read):
        self.graph = graph
        self.token = object()
        self.lock = Lock()
        self.read = read
        self.history_only = bool(_REQUEST.search(question) or (
            _ID.search(question) and re.search(r"\b(?:conversation|chat)\b", question, re.I)))
        ids = _ID.findall(question)
        self.name = GET if ids else LIST
        self.args = {"conversation_id": ids[0].lower()} if ids else {}
        own_list_request = re.fullmatch(r"show me all conversation history[.!?]?", question.strip(), re.I)
        self.refuse = not own_list_request and bool(len(ids) > 1 or _DENY.search(question) or _NAMED_SCOPE.search(question) or
                           (not ids and not re.search(r"\b(?:my|our|me)\b|list_my_conversations", question, re.I)))

    def matches(self, ctx):
        return (self.history_only and getattr(ctx, "history_token", None) is self.token
                and getattr(ctx, "graphname", None) == self.graph)

    def run(self, ctx, name, args):
        with self.lock:
            if (not self.matches(ctx) or self.read is None or self.refuse
                    or name != self.name or args != self.args):
                return denied()
            read, self.read = self.read, None
        try:
            context = read(args.get("conversation_id"))
            result = {"ok": True, "summary": "Authorized conversation history",
                      "context": context, "citations": []}
            if size(result) <= MAX_BYTES:
                return result
        except (HistoryError, StorageError):
            pass
        return denied()


@contextmanager
def bind(service, authorization, turn, question):
    grant = Grant(turn.scope.graph_name, question,
                  lambda cid: service.agent_history(authorization, turn, cid))
    token = _current.set(grant)
    try:
        yield
    finally:
        with grant.lock:
            grant.read = None
        _current.reset(token)
