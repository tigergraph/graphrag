"""Standalone staged history operations for one fenced coordinator."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import time
from dataclasses import dataclass
from threading import RLock
from uuid import UUID, uuid5

from .db import RELATIONS, GraphDB, StorageError
from .metrics import PENDING_OPERATIONS, RECOVERY_FAILURES
from .diagnostics import SCHEMA_VERSION, TOKEN_FIELDS, TraceDiagnostics

NAMESPACE = UUID("27f63af5-913a-4f31-a360-54e2ada5a413")
MAX_CONTENT = 256 * 1024
MAX_PLAN = 1024 * 1024
TERMINAL = {"SUCCEEDED", "FAILED", "CANCELLED"}


class HistoryError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def sha(value):
    return hashlib.sha256(value.encode()).hexdigest()


def key(*parts):
    return str(uuid5(NAMESPACE, canonical(parts)))


def uid(value, *, absent=False):
    if absent and value == "":
        return value
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value):
        raise HistoryError("invalid_id")
    if not UUID(value).int:
        raise HistoryError("invalid_id")
    return value


def step_key(value):
    trace, delimiter, ordinal = value.partition("/")
    uid(trace)
    if not delimiter or not re.fullmatch(r"[1-9][0-9]{0,2}", ordinal) or int(ordinal) > 128:
        raise HistoryError("invalid_step_id")
    return trace, int(ordinal)


def text(value, limit, *, required=False):
    if not isinstance(value, str) or (required and not value.strip()) or len(value.encode()) > limit:
        raise HistoryError("invalid_text")
    return value


def uint(value, *, maximum=2**63 - 2):
    if type(value) is not int or not 0 <= value <= maximum:
        raise HistoryError("invalid_integer")
    return value


def seconds(value):
    if type(value) not in {int, float} or not math.isfinite(value) or not 0 <= value <= 86400:
        raise HistoryError("invalid_duration")
    return value


def json_text(value, limit):
    try:
        return text(canonical(value), limit)
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise HistoryError("invalid_json") from None


def clock_ms():
    return time.time_ns() // 1_000_000


@dataclass(frozen=True)
class Scope:
    """Construct only from current, verified identity and graph grants."""
    principal_key: str
    graph_key: str
    graph_name: str = ""

    def __post_init__(self):
        uid(self.principal_key)
        uid(self.graph_key)
        text(self.graph_name, 256)


class Coordinator:
    """One shared instance in the only process allowed to access these APIs."""
    def __init__(self):
        self.lock = RLock()
        self.ready = False


class HistoryStore:
    def __init__(self, db: GraphDB, coordinator: Coordinator, digest_key: bytes,
                 *, visibility_timeout=5.0, timing=None, trace_retention_ms=30 * 86400000):
        if not isinstance(digest_key, bytes) or len(digest_key) < 32:
            raise ValueError("Use a stable history request digest key of at least 32 bytes")
        self.db = db
        self.coordinator = coordinator
        self.digest_key = digest_key
        self.visibility_timeout = visibility_timeout
        self.timing = timing
        self.trace_retention_ms = trace_retention_ms

    def recover_pending(self, *, writer_fenced: bool, allow_import=False):
        """Call after startup or transport failure, once previous requests are drained."""
        if writer_fenced is not True:
            raise HistoryError("writer_fence_required")
        with self.coordinator.lock:
            self.coordinator.ready = False
            PENDING_OPERATIONS.set(-1)
            try:
                pending = self.db.pending()
                PENDING_OPERATIONS.set(len(pending))
                if len(pending) > 1:
                    raise HistoryError("ambiguous_pending_operations")
                operation = self._operation(pending[0]) if pending else None
                if operation and operation["operation_kind"] == "IMPORT" and not allow_import:
                    raise HistoryError("migration_pending_requires_reviewed_resume")
                result = self._recover(operation) if operation else None
            except Exception:
                RECOVERY_FAILURES.inc()
                raise
            PENDING_OPERATIONS.set(0)
            self.coordinator.ready = True
            return result

    def _ready(self):
        if not self.coordinator.ready:
            raise HistoryError("recovery_required")

    def _timed(self, name, work):
        started = time.perf_counter()
        try:
            return work()
        finally:
            if self.timing is not None:
                self.timing(name, (time.perf_counter() - started) * 1000)

    def _wait(self, check, *, backoff=False):
        deadline = time.monotonic() + self.visibility_timeout
        interval = 0.05
        while not check():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise StorageError("Staged history did not match independent readback")
            time.sleep(min(remaining, interval))
            if backoff:
                interval = min(0.16, interval * 1.6)

    def _snapshot(self, **kinds):
        return self.db.snapshot({kind: ids for kind, ids in kinds.items()}, links=True)

    def _operation(self, ident):
        result = self.db.snapshot({"CH_Operation": [uid(ident)]}).row("CH_Operation", ident)
        if result is None or result["operation_state"] != "PREPARED":
            raise StorageError("Pending history operation is missing or changed")
        return result

    @staticmethod
    def _check_scope(conv, snapshot, scope):
        if (conv is None or conv["owner_key"] != scope.principal_key or conv["graph_key"] != scope.graph_key
                or not snapshot.member("CH_Conversation", conv["conversation_id"],
                                       scope.principal_key, "CH_OWNED_BY")):
            raise HistoryError("not_found")

    @staticmethod
    def _member(snapshot, kind, ident, conversation):
        row = snapshot.row(kind, ident)
        reverse = "CH_IN_CONVERSATION" if kind == "CH_Message" else "CH_TRACE_OF"
        if (row is None or row["conversation_id"] != conversation
                or not snapshot.member(kind, ident, conversation, reverse)):
            raise HistoryError("not_found")
        return row

    @staticmethod
    def operation_id(scope, action, conversation, request_id):
        return key(scope.principal_key, scope.graph_key, action, conversation or "new", uid(request_id))

    def new_conversation_id(self, scope, request_id):
        return key(self.operation_id(scope, "BEGIN", None, request_id), "conversation")

    def _apply(self, action, scope, request_id, conversation, expected, request, build):
        uint(expected)
        if conversation is not None:
            uid(conversation)
        op_id = self.operation_id(scope, action, conversation, request_id)
        conv_id = conversation or key(op_id, "conversation")
        creating = conversation is None or action == "IMPORT"
        fingerprint = hmac.new(self.digest_key, canonical([expected, request]).encode(), "sha256").hexdigest()
        with self.coordinator.lock:
            self._ready()
            try:
                snapshot = self._snapshot(CH_User=[scope.principal_key], CH_Conversation=[conv_id],
                                          CH_Operation=[op_id])
                conv = snapshot.row("CH_Conversation", conv_id)
                existing = snapshot.row("CH_Operation", op_id)
                if conv is not None:
                    self._check_scope(conv, snapshot, scope)
                    if (conv["lifecycle_state"] == "DELETED" and action != "DELETE"
                            and not (action == "IMPORT" and existing)):
                        raise HistoryError("not_found")
                if existing is not None:
                    if conv is None:
                        raise HistoryError("not_found")
                    if existing["request_digest"] != fingerprint:
                        raise HistoryError("request_conflict")
                    if existing["operation_state"] != "COMMITTED":
                        raise StorageError("Unresolved operation requires fenced recovery")
                    return {**json.loads(existing["result_json"]), "replayed": True}
                if creating:
                    if conv is not None or expected != 0:
                        raise HistoryError("revision_conflict")
                elif conv is None or conv["lifecycle_state"] != "ACTIVE":
                    raise HistoryError("not_found")
                elif conv["revision_no"] != expected:
                    raise HistoryError("revision_conflict")
                plan = build(snapshot, conv, conv_id, op_id)
                if action == "BEGIN":
                    plan["new"]["CH_Message"][plan["result"]["question_id"]]["request_digest"] = fingerprint
                plan["before"] = conv
                plan["publication"]["revision_no"] = expected + 1
                result = plan["result"]
                result.update(conversation_id=conv_id, revision=expected + 1, operation_id=op_id)
                serialized = json_text(plan, MAX_PLAN)
                now = clock_ms()
                operation = dict(operation_id=op_id, principal_key=scope.principal_key, graph_key=scope.graph_key,
                                 conversation_id=conv_id, operation_kind=action, request_id=request_id,
                                 expected_revision=expected, target_revision=expected + 1,
                                 request_digest=fingerprint, plan_digest=sha(serialized), plan_json=serialized,
                                 operation_state="PREPARED", result_json="{}", created_ms=now, updated_ms=now)
                self._preflight(plan)
                self.coordinator.ready = False
                PENDING_OPERATIONS.set(-1)
                self._timed("journal_reserve", lambda: self._record("CH_Operation", op_id, operation, create=True))
                PENDING_OPERATIONS.set(1)
                recovered = self._recover(operation, freshly_reserved=True)
                PENDING_OPERATIONS.set(0)
                self.coordinator.ready = True
                return recovered
            except Exception as exc:
                if not isinstance(exc, HistoryError):
                    self.coordinator.ready = False
                    PENDING_OPERATIONS.set(-1)
                raise

    def _record(self, kind, ident, fields, *, create=False):
        self.db.vertices({kind: {ident: fields}}, create=create, atomic=not create)
        self._wait(lambda: fields_match(self.db.snapshot({kind: [ident]}).row(kind, ident), fields))

    @staticmethod
    def _ids(plan):
        pub = plan["publication"]
        result = {"CH_Conversation": {pub["conversation_id"]}, "CH_User": {pub["owner_key"]}}
        for group in ("new", "updated"):
            for kind, rows in plan[group].items():
                result.setdefault(kind, set()).update(rows)
        for edge, source, target in plan["edges"]:
            src, dst, _ = RELATIONS[edge]
            result.setdefault(src, set()).add(source)
            result.setdefault(dst, set()).add(target)
        return result

    def _preflight(self, plan):
        ids = self._ids(plan)
        for kind, keys in ids.items():
            for ident in keys:
                if kind == "CH_TraceStep":
                    trace, ordinal = step_key(ident)
                    step = plan["new"][kind][ident]
                    if (step["trace_id"], step["step_no"]) != (trace, ordinal):
                        raise HistoryError("invalid_step_id")
                else:
                    uid(ident)
        if plan["new"]:
            fresh = self.db.snapshot({kind: list(records) for kind, records in plan["new"].items()})
            if any(fresh.rows[kind] for kind in plan["new"]):
                raise HistoryError("id_collision")

    def _verify(self, plan, *, edges):
        view = self.db.snapshot(self._ids(plan), links=edges)
        for group in ("new", "updated"):
            for kind, rows in plan[group].items():
                if any(not fields_match(view.row(kind, ident), attrs) for ident, attrs in rows.items()):
                    return False
        public = plan["publication"]
        for edge, source, target in plan["edges"]:
            origin, dest, reverse = RELATIONS[edge]
            for kind, ident in ((origin, source), (dest, target)):
                row = view.row(kind, ident)
                if row is None:
                    return False
                if kind in {"CH_Message", "CH_Trace"} and row["conversation_id"] != public["conversation_id"]:
                    return False
                if kind == "CH_TraceStep" and row["trace_id"] != source:
                    return False
            if edges and not (view.connected(edge, source, target) and view.connected(reverse, target, source)):
                return False
        if edges and not view.member("CH_Conversation", public["conversation_id"], public["owner_key"], "CH_OWNED_BY"):
            return False
        if edges:
            for kind, reverse in (("CH_Message", "CH_IN_CONVERSATION"), ("CH_Trace", "CH_TRACE_OF")):
                if any(not view.member(kind, ident, public["conversation_id"], reverse) for ident in view.rows[kind]):
                    return False
        return True

    def _recover(self, op, *, freshly_reserved=False):
        if sha(op["plan_json"]) != op["plan_digest"]:
            raise StorageError("Journal plan digest does not match")
        plan = json.loads(op["plan_json"])
        pub, before = plan["publication"], plan["before"]
        ident = op["conversation_id"]
        if (pub["conversation_id"], pub["owner_key"], pub["graph_key"], pub["revision_no"]) != (
            ident, op["principal_key"], op["graph_key"], op["target_revision"]
        ):
            raise StorageError("Journal target or scope is inconsistent")
        marker = {**(before or pub), "lifecycle_state": "WRITING"}
        if before is None:
            marker.update(revision_no=0, last_seq=0, tail_message_id="", active_trace_id="")
        # The new reservation follows the scoped room snapshot and collision
        # check under the same writer fence. The journal cannot change those rows.
        observed = before if freshly_reserved else self.db.snapshot(
            {"CH_Conversation": [ident]}).row("CH_Conversation", ident)
        if fields_match(observed, pub):
            self._timed("verification", lambda: self._wait(lambda: self._verify(plan, edges=True), backoff=True))
        else:
            if not fields_match(observed, marker):
                if not (observed is None and before is None or before is not None and fields_match(observed, before)):
                    raise StorageError("History revision or lifecycle no longer matches pending intent")
                self._timed("marker", lambda: self._record("CH_Conversation", ident, marker, create=before is None))
            self._timed("materialization", lambda: self._materialize(plan, freshly_reserved=freshly_reserved))
            self._timed("verification", lambda: self._wait(lambda: self._verify(plan, edges=True), backoff=True))
            self._timed("publication", lambda: self._record("CH_Conversation", ident, pub))
        result = plan["result"]
        if op["operation_kind"] == "FINISH":
            trace = plan["updated"]["CH_Trace"][result["trace_id"]]
            if (result.get("answer_id") or trace["format_version"] == SCHEMA_VERSION) and trace["expires_ms"] > clock_ms() + 1000:
                self._timed("trace_visibility", lambda: self._wait(lambda: self._visible_trace(op, trace, result), backoff=True))
        if op["operation_kind"] == "IMPORT":
            for trace_id, trace in plan["new"].get("CH_Trace", {}).items():
                if trace["expires_ms"] > clock_ms() + 1000:
                    target = {"answer_id": trace["answer_message_id"], "trace_id": trace_id}
                    self._timed("trace_visibility", lambda: self._wait(
                        lambda: self._visible_trace(op, trace, target), backoff=True))
        self._timed("journal_receipt", lambda: self._record("CH_Operation", op["operation_id"], {
            "operation_state": "COMMITTED", "plan_json": "", "result_json": canonical(result),
            "updated_ms": clock_ms(),
        }))
        return result

    def _visible_trace(self, op, trace, result):
        # Verify the normal protected query, while keeping diagnostics internal.
        # Ordinary reads never retry or reinterpret an authorization denial.
        message_id = result["answer_id"] or trace["question_message_id"]
        selector = {} if result["answer_id"] else {"by_question": True}
        view = self.db.query("ch_get_trace", {
            "principal_key": op["principal_key"], "graph_keys": [op["graph_key"]],
            "answer_message_id": message_id, "trace_allowed": True,
            "read_committed": True, **selector,
        })
        return (view.get("status") == "ok"
                and [row["v_id"] for row in view["trace"]] == [result["trace_id"]]
                and [row["v_id"] for row in view["question"]] == [trace["question_message_id"]]
                and [row["v_id"] for row in view["answer"]] == ([result["answer_id"]] if result["answer_id"] else [])
                and len(view["steps"]) == trace["kept_steps"])

    def _materialize(self, plan, *, freshly_reserved=False):
        # Create-only batches must remain replayable even after a partial write.
        rows_to_create = plan["new"]
        fresh = self.db.snapshot({kind: list(rows) for kind, rows in rows_to_create.items()}) if (
            rows_to_create and not freshly_reserved) else None
        missing = rows_to_create if freshly_reserved else {}
        if fresh is not None:
            for kind, rows in plan["new"].items():
                for ident, expected in rows.items():
                    existing = fresh.row(kind, ident)
                    if existing is None:
                        missing.setdefault(kind, {})[ident] = expected
                    elif not fields_match(existing, expected):
                        raise StorageError("Staged new vertex exists with different attributes")
        self.db.vertices(missing, create=True)
        self.db.vertices(plan["updated"])
        self._wait(lambda: self._verify(plan, edges=False))
        self.db.edges(plan["edges"])

    def begin_turn(self, scope, request_id, expected_revision, question, *, conversation_id=None,
                   new=False, parent_id="", title="", model="", engine="classic"):
        if type(new) is not bool or new != (conversation_id is None) or new and parent_id:
            raise HistoryError("explicit_creation_required")
        uid(parent_id, absent=True)
        text(question, MAX_CONTENT, required=True)
        text(title, 512)
        text(model, 256)
        text(engine, 64, required=True)

        def build(snapshot, conv, ident, op_id):
            now = clock_ms()
            user, trace = key(op_id, "question"), key(op_id, "trace")
            is_new = conv is None
            if is_new:
                conv = dict(conversation_id=ident, owner_key=scope.principal_key, graph_key=scope.graph_key,
                            graph_name=scope.graph_name, display_title=title, created_ms=now,
                            updated_ms=now, deleted_ms=0, lifecycle_state="ACTIVE", last_seq=0,
                            tail_message_id="", active_trace_id="", revision_no=0)
            if conv["active_trace_id"]:
                raise HistoryError("turn_in_progress")
            tail = conv["tail_message_id"]
            if tail or parent_id:
                ref = self._snapshot(CH_Conversation=[ident], CH_Message=[i for i in (tail, parent_id) if i])
                if tail and self._member(ref, "CH_Message", tail, ident)["sequence_no"] != conv["last_seq"]:
                    raise HistoryError("invalid_tail")
                if parent_id:
                    parent = self._member(ref, "CH_Message", parent_id, ident)
                    if parent["role_name"] != "system" or not 1 <= parent["sequence_no"] <= conv["last_seq"]:
                        raise HistoryError("invalid_parent")
            seq = uint(conv["last_seq"]) + 1
            msg = message(ident, parent_id, seq, trace, "user", question, model, now)
            msg["turn_state"] = "RUNNING"
            trace_fields = dict(conversation_id=ident, request_id=request_id, question_message_id=user,
                                answer_message_id="", engine_name=engine, trace_state="RUNNING",
                                started_ms=now, finished_ms=0, expires_ms=0, latency_s=0,
                                input_tokens=-1, output_tokens=-1, total_tokens=-1, error_code="",
                                format_version=1, metadata_json="{}", kept_steps=0, omitted_steps=0,
                                is_truncated=False)
            inserted = {"CH_Message": {user: msg}, "CH_Trace": {trace: trace_fields}}
            edges = [("CH_HAS_MESSAGE", ident, user), ("CH_HAS_TRACE", ident, trace),
                     ("CH_FOR_QUESTION", trace, user)]
            if is_new:
                if snapshot.row("CH_User", scope.principal_key) is None:
                    inserted["CH_User"] = {scope.principal_key: {"created_ms": now}}
                edges.append(("CH_OWNS", scope.principal_key, ident))
            edges.extend((e, user, ref_id) for e, ref_id in (("CH_PREVIOUS", tail), ("CH_REPLIES_TO", parent_id)) if ref_id)
            publication = dict(conv, last_seq=seq, tail_message_id=user, active_trace_id=trace, updated_ms=now)
            return make_plan(publication, {"status": "running", "question_id": user, "trace_id": trace},
                             new=inserted, edges=edges)

        return self._apply("BEGIN", scope, request_id, conversation_id, expected_revision,
                           [question, new, parent_id, title, model, engine, scope.graph_name], build)

    def finish_turn(self, scope, request_id, conversation_id, expected_revision, trace_id, *,
                    outcome, answer=None, model="", duration_s=0, metadata=None, steps=(),
                    error_code="", omitted_steps=0, response_kind="message", answered_question=None,
                    sources=None, diagnostics: TraceDiagnostics | None = None):
        uid(conversation_id)
        uid(trace_id)
        if not isinstance(outcome, str) or outcome not in TERMINAL or outcome == "SUCCEEDED" and answer is None:
            raise HistoryError("invalid_terminal_outcome")
        if answer is not None:
            text(answer, MAX_CONTENT)
        text(model, 256)
        text(error_code, 64)
        text(response_kind, 64, required=True)
        if answered_question is not None and type(answered_question) is not bool:
            raise HistoryError("invalid_answer_flag")
        if sources is not None and not isinstance(sources, dict):
            raise HistoryError("invalid_json")
        sources_json = json_text({} if sources is None else sources, 16 * 1024)
        seconds(duration_s)
        if diagnostics is not None:
            if metadata is not None or steps or omitted_steps:
                raise HistoryError("invalid_trace_payload")
            metadata, steps, omitted_steps = diagnostics.metadata, diagnostics.steps, diagnostics.omitted_steps
        uint(omitted_steps)
        if metadata is not None and not isinstance(metadata, dict):
            raise HistoryError("invalid_json")
        summary = json_text({} if metadata is None else metadata, 32 * 1024)
        clean_steps = trace_steps(trace_id, steps)
        if sum(len(json_text(v, 8192).encode()) for v in clean_steps.values()) + len(summary.encode()) > 256 * 1024:
            raise HistoryError("trace_payload_too_large")

        def build(_, conv, ident, op_id):
            if conv["active_trace_id"] != trace_id:
                raise HistoryError("turn_mismatch")
            tail = uid(conv["tail_message_id"])
            state = self._snapshot(CH_Conversation=[ident], CH_Trace=[trace_id], CH_Message=[tail])
            trace = self._member(state, "CH_Trace", trace_id, ident)
            question = self._member(state, "CH_Message", tail, ident)
            if (trace["trace_state"] != "RUNNING" or trace["question_message_id"] != tail
                    or question["turn_key"] != trace_id or question["role_name"] != "user"
                    or question["turn_state"] != "RUNNING" or question["sequence_no"] != conv["last_seq"]
                    or not state.connected("CH_FOR_QUESTION", trace_id, tail)
                    or not state.connected("CH_QUESTION_TRACE", tail, trace_id)):
                raise HistoryError("turn_mismatch")
            now = max(clock_ms(), trace["started_ms"])
            answer_id = key(trace_id, "answer") if answer is not None else ""
            next_seq = uint(conv["last_seq"]) + bool(answer_id)
            new_rows = {"CH_TraceStep": clean_steps} if clean_steps else {}
            edges = [("CH_HAS_STEP", trace_id, step) for step in clean_steps]
            if answer_id:
                reply = message(ident, tail, next_seq, trace_id, "system", answer, model, now)
                reply.update(response_time_s=duration_s, response_kind=response_kind,
                             answer_flag=int(outcome == "SUCCEEDED" if answered_question is None else answered_question),
                             sources_json=sources_json)
                new_rows["CH_Message"] = {answer_id: reply}
                edges += [("CH_HAS_MESSAGE", ident, answer_id), ("CH_REPLIES_TO", answer_id, tail),
                          ("CH_PREVIOUS", answer_id, tail), ("CH_FOR_MESSAGE", trace_id, answer_id)]
            terminal = dict(trace, trace_state=outcome, answer_message_id=answer_id, finished_ms=now,
                            expires_ms=now + self.trace_retention_ms, latency_s=duration_s, error_code=error_code,
                            metadata_json=summary, kept_steps=len(clean_steps), omitted_steps=omitted_steps,
                            is_truncated=bool(omitted_steps or any(s["is_truncated"] for s in clean_steps.values())))
            if diagnostics is not None:
                terminal.update(engine_name=diagnostics.engine, format_version=SCHEMA_VERSION,
                                **{name: diagnostics.totals.get(name, -1) for name in TOKEN_FIELDS})
                terminal["is_truncated"] |= diagnostics.retrieval.get("is_truncated", False)
            updates = {"CH_Trace": {trace_id: terminal},
                       "CH_Message": {tail: dict(question, turn_state=outcome, updated_ms=now)}}
            pub = dict(conv, active_trace_id="", tail_message_id=answer_id or tail, last_seq=next_seq, updated_ms=now)
            return make_plan(pub, {"status": outcome.lower(), "trace_id": trace_id, "answer_id": answer_id},
                             new=new_rows, updated=updates, edges=edges)

        intent = [trace_id, outcome, answer, model, duration_s, summary, clean_steps, error_code, omitted_steps]
        if response_kind != "message" or answered_question is not None or sources is not None:
            intent.extend([response_kind, answered_question, sources_json])
        if diagnostics is not None:
            intent.append(SCHEMA_VERSION)
        return self._apply("FINISH", scope, request_id, conversation_id, expected_revision, intent, build)

    def update_feedback(self, scope, request_id, conversation_id, expected_revision, message_id,
                        vote, comment=""):
        uid(conversation_id)
        uid(message_id)
        uint(vote, maximum=2)
        text(comment, 4096)

        def build(_, conv, ident, op_id):
            if conv["active_trace_id"]:
                raise HistoryError("turn_in_progress")
            snapshot = self._snapshot(CH_Conversation=[ident], CH_Message=[message_id])
            current = self._member(snapshot, "CH_Message", message_id, ident)
            if current["role_name"] != "system":
                raise HistoryError("not_found")
            now = clock_ms()
            updated = dict(current, feedback_code=vote, feedback_comment=comment, updated_ms=now)
            return make_plan(dict(conv, updated_ms=now), {"status": "updated", "message_id": message_id},
                             updated={"CH_Message": {message_id: updated}})

        return self._apply("FEEDBACK", scope, request_id, conversation_id, expected_revision,
                           [message_id, vote, comment], build)

    def soft_delete(self, scope, request_id, conversation_id, expected_revision):
        uid(conversation_id)

        def build(_, conv, ident, op_id):
            now = clock_ms()
            updates = {}
            if trace_id := conv["active_trace_id"]:
                question_id = conv["tail_message_id"]
                state = self._snapshot(CH_Conversation=[ident], CH_Trace=[trace_id], CH_Message=[question_id])
                trace = self._member(state, "CH_Trace", trace_id, ident)
                question = self._member(state, "CH_Message", question_id, ident)
                if (trace["trace_state"] != "RUNNING" or trace["question_message_id"] != question_id
                        or question["turn_key"] != trace_id or question["turn_state"] != "RUNNING"):
                    raise HistoryError("turn_mismatch")
                now = max(now, trace["started_ms"])
                updates = {
                    "CH_Trace": {trace_id: dict(trace, trace_state="CANCELLED", finished_ms=now,
                                               expires_ms=now + self.trace_retention_ms, error_code="conversation_deleted",
                                               latency_s=min(86400, (now - trace["started_ms"]) / 1000))},
                    "CH_Message": {question_id: dict(question, turn_state="CANCELLED", updated_ms=now)},
                }
            return make_plan(dict(conv, lifecycle_state="DELETED", deleted_ms=now, updated_ms=now,
                                  active_trace_id=""), {"status": "deleted"}, updated=updates)

        return self._apply("DELETE", scope, request_id, conversation_id, expected_revision, [], build)

    def _read(self, name, scope, **params):
        with self.coordinator.lock:
            self._ready()
            return self.db.query(name, dict(principal_key=scope.principal_key, graph_keys=[scope.graph_key],
                                            read_committed=True, **params))

    def list_conversations(self, scope, *, page_size=25, before_updated_ms=0, before_id=""):
        result = self._read("ch_list_conversations", scope, page_size=page_size,
                            before_updated_ms=uint(before_updated_ms), before_id=uid(before_id, absent=True))
        result["conversations"].sort(key=lambda row: row_order(row, "Rows", "updated_ms", "conversation_id"),
                                     reverse=True)
        return result

    def messages(self, scope, conversation_id, *, page_size=25, before_id=""):
        result = self._read("ch_get_messages", scope, conversation_id=uid(conversation_id),
                            page_size=page_size, before_id=uid(before_id, absent=True))
        result["messages"].sort(key=lambda row: row_order(row, "Rows", "sequence_no", "message_id"))
        return result

    def context(self, scope, conversation_id, *, branch_message_id=""):
        return self._read("ch_get_context", scope, conversation_id=uid(conversation_id),
                          branch_message_id=uid(branch_message_id, absent=True))

    def trace(self, scope, answer_message_id, *, trace_allowed, by_question=False):
        if type(trace_allowed) is not bool:
            raise HistoryError("invalid_trace_role")
        selector = {"by_question": True} if by_question else {}
        result = self._read("ch_get_trace", scope, answer_message_id=uid(answer_message_id),
                            trace_allowed=trace_allowed, **selector)
        result["steps"].sort(key=lambda row: row_order(row, "Steps", "step_no", "step_id"))
        return result


def fields_match(stored, fields):
    if stored is None:
        return False
    for name, expected in fields.items():
        observed = stored.get(name)
        if observed == expected:
            continue
        # TigerGraph's JSON serialization can round DOUBLE to a neighboring
        # representable value. Scope that tolerance to known duration columns.
        if (name in {"latency_s", "duration_s", "response_time_s"}
                and isinstance(observed, float) and isinstance(expected, float)
                and math.isfinite(observed) and math.isfinite(expected)
                and abs(observed - expected) <= 2 * math.ulp(expected)):
            continue
        return False
    return True


def row_order(row, alias, first, second):
    attrs = row["attributes"]
    return attrs[f"{alias}.{first}"], attrs[f"{alias}.{second}"]


def make_plan(publication, result, *, new=None, updated=None, edges=()):
    return dict(publication=publication, result=result, new=new or {}, updated=updated or {}, edges=list(edges))


def message(conversation, parent, seq, turn, role, content, model, now):
    return dict(conversation_id=conversation, parent_id=parent, sequence_no=seq, turn_key=turn,
                request_digest="", turn_state="", role_name=role, content_text=content,
                model_name=model, created_ms=now, updated_ms=now, response_time_s=0,
                feedback_code=0, feedback_comment="", response_kind="", answer_flag=-1, sources_json="{}")


def trace_steps(trace, steps):
    if not isinstance(steps, (list, tuple)) or len(steps) > 128:
        raise HistoryError("invalid_steps")
    rows = {}
    for ordinal, item in enumerate(steps, 1):
        if not isinstance(item, dict) or set(item) - {
            "node", "kind", "duration_s", "input", "output", "usage", "is_truncated",
        } or type(item.get("is_truncated", False)) is not bool:
            raise HistoryError("invalid_steps")
        rows[f"{trace}/{ordinal}"] = dict(
            trace_id=trace, step_no=ordinal, node_name=text(item.get("node", "unknown"), 128, required=True),
            step_kind=text(item.get("kind", "unknown"), 128, required=True),
            duration_s=seconds(item.get("duration_s", 0)), input_json=json_text(item.get("input"), 4096),
            output_json=json_text(item.get("output"), 4096), usage_json=json_text(item.get("usage"), 2048),
            is_truncated=item.get("is_truncated", False),
        )
    return rows
