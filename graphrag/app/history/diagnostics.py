"""Per-turn allowlist for observable execution diagnostics."""

from contextvars import ContextVar
from dataclasses import dataclass
from itertools import islice
from threading import Lock


SCHEMA_VERSION = 2
MAX_STEPS = 64
MAX_CITATIONS = 32
MAX_CITATION_CANDIDATES = 256
TOKEN_FIELDS = ("input_tokens", "output_tokens", "total_tokens")
ENGINES = frozenset({"classic", "planned", "react", "triage", "unknown"})
CLASSIC_NODES = frozenset({
    "entry", "generate_answer", "lookup_history", "map_question_to_schema",
    "generate_function", "supportai", "merge_history_context", "rewrite_question",
    "apologize", "greet", "generate_cypher",
})
NODES = CLASSIC_NODES | {"plan", "replan", "context_review", "fallback_plan",
                         "answer", "react_iteration", "tool", "triage", "classic_fallback"}
TOOLS = frozenset({
    "list_my_conversations", "get_my_conversation",
    "graphrag__get_schema", "graphrag__structural_retrieve", "graphrag__hybrid_search",
    "graphrag__similarity_search", "graphrag__contextual_search", "graphrag__community_search",
})
METHODS = frozenset({"hybridsearch", "similaritysearch", "contextualsearch", "communitysearch",
                     "hybrid", "similarity", "contextual", "community",
                     "inquiryai", "supportai", "cypher", "history"})
KINDS = frozenset({"node", "plan", "tool", "model", "answer"})
_current = ContextVar("private_history_trace", default=None)


def enum(value, allowed, default=None):
    return value if type(value) is str and value in allowed else default


def count(value, maximum=1_000_000_000):
    return value if type(value) is int and 0 <= value <= maximum else None


def duration(value):
    if type(value) in (int, float) and 0 <= value <= 86400:
        return round(value, 6)
    return 0


def usage_fields(raw):
    if type(raw) is not dict:
        return {}
    fields = {name: value for name in TOKEN_FIELDS if (value := count(raw.get(name))) is not None}
    cost = raw.get("cost")
    if type(cost) in (int, float) and 0 <= cost <= 100000:
        fields["cost"] = round(cost, 8)
    return fields


def retrieval_count(context):
    result = context.get("result") if type(context) is dict else None
    hits = result.get("final_retrieval") if type(result) is dict else None
    return len(hits) if type(hits) is dict else None


def citation_display(sources):
    """Use retrieved evidence order to label citations without copying its keys or text."""
    if type(sources) is not dict:
        return {}, {}
    result = sources.get("result")
    hits = result.get("final_retrieval") if type(result) is dict else None
    selected, retrieved = sources.get("citations"), sources.get("retrieved_citations")
    if type(hits) is dict:
        retrieved = hits
        marked = sources.get("reasoning")
        selected = [item[2:] for item in islice(marked, MAX_CITATION_CANDIDATES)
                    if type(item) is str and 2 < len(item) <= 514 and item.startswith("* ")] if type(marked) is list else []
    if type(retrieved) not in (list, dict):
        return {}, {}
    allowed = {item for item in islice(selected, MAX_CITATION_CANDIDATES)
               if type(item) is str and 0 < len(item) <= 512} if type(selected) is list else set()
    keys = dict.fromkeys(item for item in islice(retrieved, MAX_CITATION_CANDIDATES)
                         if type(item) is str and 0 < len(item) <= 512)
    ordinals = [index for index, item in enumerate(keys, 1) if item in allowed]
    info = {"retrieved_count": min(len(retrieved), 1_000_000_000),
            "matched_citations": len(ordinals), "selected_ordinals": ordinals[:MAX_CITATIONS],
            "is_truncated": (len(retrieved) > MAX_CITATION_CANDIDATES or len(ordinals) > MAX_CITATIONS
                             or type(selected) is list and len(selected) > MAX_CITATION_CANDIDATES)}
    visible = [f"Source {index}" for index in ordinals[:MAX_CITATIONS]]
    return ({"reasoning": ["* " + label for label in visible], "citations": visible} if visible else {}), info


@dataclass(frozen=True)
class TraceDiagnostics:
    engine: str
    steps: tuple
    totals: dict
    retrieval: dict
    omitted_steps: int

    @property
    def metadata(self):
        return {"engine": self.engine, "token_usage": self.totals, "retrieval": self.retrieval}


class TraceRecorder:
    def __init__(self):
        self.lock = Lock()
        self.engine = "unknown"
        self.steps = []
        self.totals = {}
        self.omitted = 0
        self.closed = False

    def __enter__(self):
        self.binding = _current.set(self)
        return self

    def __exit__(self, *_):
        _current.reset(self.binding)

    def observe(self, node, elapsed, *, kind, usage, tool, ok, retrieved, method):
        with self.lock:
            if self.closed:
                return
            tokens = usage_fields(usage)
            for name, value in tokens.items():
                maximum = 100000 if name == "cost" else 1_000_000_000
                self.totals[name] = min(maximum, self.totals.get(name, 0) + value)
            if node not in NODES or len(self.steps) >= MAX_STEPS:
                self.omitted += 1
                return
            output = {}
            if tool is not None:
                output["tool"] = enum(tool, TOOLS, "restricted_tool")
            if type(ok) is bool:
                output["ok"] = ok
            if (hits := count(retrieved)) is not None:
                output["retrieved_count"] = hits
            if selected := enum(method, METHODS):
                output["retriever"] = selected
            self.steps.append({"node": node, "kind": enum(kind, KINDS, "node"),
                               "duration_s": duration(elapsed), "output": output, "usage": tokens})

    def freeze(self, sources=None):
        citations, retrieval = citation_display(sources)
        with self.lock:
            self.closed = True
            return TraceDiagnostics(self.engine, tuple(self.steps), usage_fields(self.totals), retrieval,
                                    self.omitted), citations


def trace_engine(engine):
    if recorder := _current.get():
        with recorder.lock:
            if not recorder.closed:
                recorder.engine = enum(engine, ENGINES, "unknown")


def private_trace_enabled():
    return _current.get() is not None


def observe(node, elapsed, *, kind="node", usage=None, tool=None, ok=None, retrieved=None, method=None):
    if recorder := _current.get():
        recorder.observe(enum(node, NODES), elapsed, kind=kind, usage=usage, tool=tool, ok=ok,
                         retrieved=retrieved, method=method)
