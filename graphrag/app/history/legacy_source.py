"""Read-only parsing and projection of a frozen legacy history export."""

import hashlib
import json
import os
import sqlite3
import stat
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from . import diagnostics
from .identity import NAME, unambiguous_json
from .store import (
    MAX_CONTENT,
    HistoryError,
    canonical,
    key,
    message,
    seconds,
    text,
    trace_steps,
    uid,
    uint,
)

DAY = 86400000
MAX_TRACE_BYTES = 4 * 1024 * 1024
UTC_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
CONVERSATION_COLUMNS = (
    "id created_at updated_at deleted_at user_id conversation_id name"
)
MESSAGE_COLUMNS = (
    "id created_at updated_at deleted_at conversation_id message_id parent_id "
    "model_name content role response_time feedback comment"
)


def datetime_value(value):
    try:
        value = datetime.fromisoformat(value)
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        raise HistoryError("invalid_timestamp") from None


def milliseconds(value):
    delta = datetime_value(value) - UTC_EPOCH
    return uint(delta // timedelta(milliseconds=1))


def source_file(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def source_connection(path):
    if (
        not path.is_file()
        or path.is_symlink()
        or any(
            path.with_name(path.name + suffix).exists()
            for suffix in ("-wal", "-shm", "-journal")
        )
    ):
        raise HistoryError("source_requires_closed_sqlite_snapshot")
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise HistoryError("sqlite_integrity_check_failed")
        for name, required in (
            ("conversations", CONVERSATION_COLUMNS),
            ("messages", MESSAGE_COLUMNS),
        ):
            schema = db.execute(
                "SELECT type FROM sqlite_schema WHERE name=?", (name,)
            ).fetchone()
            columns = {row["name"] for row in db.execute(f"PRAGMA table_info({name})")}
            if (
                schema is None
                or schema["type"] != "table"
                or not set(required.split()) <= columns
            ):
                raise HistoryError("unexpected_sqlite_schema")
        return db
    except BaseException:
        db.close()
        raise


def reject_constant(_):
    raise ValueError("Nonfinite JSON")


def json_object(raw):
    result = json.loads(
        raw, object_pairs_hook=unambiguous_json, parse_constant=reject_constant
    )
    if not isinstance(result, dict):
        raise ValueError("Expected an object")
    return result


def reference(value):
    try:
        return uid(value)
    except HistoryError:
        return None


def optional_string(value, limit):
    return text("" if value is None else value, limit)


def is_owner(value):
    return (
        isinstance(value, str)
        and not value.startswith("__")
        and NAME.fullmatch(value) is not None
    )


class TraceFiles:
    def __init__(self, directory, reject):
        if not directory.is_dir() or directory.is_symlink():
            raise HistoryError("trace_directory_required")
        self.paths = {}
        self.used = set()
        self.reject = reject
        self.inventory = []
        for path in sorted(directory.glob("*.json")):
            ident = reference(path.stem)
            if ident is None or path.is_symlink() or not path.is_file():
                reject("trace", ident, "invalid_trace_filename")
                continue
            self.paths[ident] = path

    def read(self, ident):
        if ident not in self.paths:
            return None
        self.used.add(ident)
        path = self.paths[ident]
        with path.open("rb") as stream:
            before = os.fstat(stream.fileno())
            raw = stream.read(MAX_TRACE_BYTES + 1)
            after = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or (before.st_mtime_ns, before.st_size) != (
            after.st_mtime_ns,
            after.st_size,
        ):
            raise HistoryError("trace_snapshot_changed")
        self.inventory.append(
            [ident, before.st_mtime_ns, before.st_size, hashlib.sha256(raw).hexdigest()]
        )
        if len(raw) > MAX_TRACE_BYTES:
            raise HistoryError("trace_file_too_large")
        return json_object(raw), before.st_mtime_ns // 1_000_000

    def finish(self):
        for ident in sorted(self.paths.keys() - self.used):
            self.reject("trace", ident, "no_eligible_message")
            try:
                self.read(ident)
            except HistoryError as error:
                if error.code == "trace_snapshot_changed":
                    raise
            except (ValueError, RecursionError):
                pass


def usage(raw):
    if not isinstance(raw, dict):
        return {}
    return {
        field: number
        for field in diagnostics.TOKEN_FIELDS
        if (number := diagnostics.count(raw.get(field))) is not None
    }


def clean_trace(data):
    """Copy only fixed labels and numeric diagnostics into the journal."""
    sources = data.get("query_sources")
    sources = sources if isinstance(sources, dict) else {}
    engine = diagnostics.enum(sources.get("engine"), diagnostics.ENGINES, "unknown")
    raw_steps = sources.get("agent_steps") or []
    if not isinstance(raw_steps, list):
        raise HistoryError("invalid_trace_steps")
    clean = []
    for raw in raw_steps[: diagnostics.MAX_STEPS]:
        if not isinstance(raw, dict):
            continue
        tool = diagnostics.enum(raw.get("tool"), diagnostics.TOOLS)
        node = diagnostics.enum(raw.get("node"), diagnostics.NODES)
        if node is None and raw.get("node") == "synthesize":
            node = "answer"
        if tool:
            node = "tool"
        if node is None:
            continue
        output = {"tool": tool} if tool else {}
        clean.append(
            {
                "node": node,
                "kind": diagnostics.enum(raw.get("kind"), diagnostics.KINDS, "node"),
                "duration_s": float(diagnostics.duration(raw.get("duration_s"))),
                "output": output,
                "usage": usage(raw.get("usage")),
                "is_truncated": True,
            }
        )
    totals = usage(sources.get("token_usage"))
    return clean, engine, totals, len(raw_steps) - len(clean)


def projected_trace(snapshot, owner, source, imported, capture_ms, archive):
    ident = source["message_id"]
    pair = archive.read(ident)
    if pair is None:
        return None
    data, mtime_ms = pair
    parent = imported.get(source["parent_id"])
    if (
        source["role_name"] != "system"
        or parent is None
        or parent["role_name"] != "user"
        or data.get("message_id") != ident
        or data.get("username") != owner
        or data.get("conversation_id") != source["conversation_id"]
        or data.get("user_query") != parent["content_text"]
        or data.get("natural_language_response") != source["content_text"]
    ):
        raise HistoryError("trace_binding_mismatch")
    stamp = data.get("timestamp")
    if (
        type(stamp) not in {float, int}
        or not 0 < stamp <= capture_ms / 1000
        or mtime_ms <= 0
        or mtime_ms > capture_ms
    ):
        raise HistoryError("invalid_trace_timestamp")
    finished = int(stamp * 1000)
    if finished < parent["created_ms"]:
        raise HistoryError("invalid_trace_timestamp")
    expires = mtime_ms + 30 * DAY
    if expires <= capture_ms:
        raise HistoryError("trace_expired_at_snapshot")
    clean, engine, totals, omitted = clean_trace(data)
    trace_id = parent["turn_key"]
    elapsed = float(seconds(data.get("response_time", source["response_time_s"])))
    code = "agent_failed" if data.get("error") else ""
    summary = dict(
        conversation_id=source["conversation_id"],
        request_id=key(snapshot, ident, "legacy-trace"),
        question_message_id=parent["message_id"],
        answer_message_id=ident,
        engine_name=engine,
        trace_state="FAILED" if code else "LEGACY",
        started_ms=parent["created_ms"],
        finished_ms=finished,
        expires_ms=expires,
        latency_s=elapsed,
        error_code=code,
        format_version=diagnostics.SCHEMA_VERSION,
        metadata_json=canonical({"engine": engine, "token_usage": totals}),
        kept_steps=len(clean),
        omitted_steps=omitted,
        is_truncated=bool(omitted or clean),
        **{field: totals.get(field, -1) for field in diagnostics.TOKEN_FIELDS},
    )
    answer_flag = data.get("answered_question")
    return (
        trace_id,
        summary,
        trace_steps(trace_id, clean),
        (int(answer_flag) if type(answer_flag) is bool else -1),
    )


def project_room(row, message_rows, scope, snapshot, capture_ms, archive):
    cid = uid(row["conversation_id"])
    created, updated = milliseconds(row["created_at"]), milliseconds(row["updated_at"])
    deleted = milliseconds(row["deleted_at"]) if row["deleted_at"] is not None else 0
    if (
        created <= 0
        or updated < created
        or updated > capture_ms
        or (row["deleted_at"] is not None and not created <= deleted <= capture_ms)
    ):
        raise HistoryError("invalid_timestamp")
    states = "DELETED" if deleted else "ACTIVE"
    if not deleted and any(item["deleted_at"] is not None for item in message_rows):
        raise HistoryError("partially_deleted_conversation")
    ordered = (
        sorted(
            message_rows,
            key=lambda item: (datetime_value(item["created_at"]), item["id"]),
        )
        if not deleted
        else []
    )
    imported, traces, steps = {}, {}, {}
    edges = [("CH_OWNS", scope.principal_key, cid)]
    tail = ""
    for ordinal, item in enumerate(ordered, 1):
        mid = uid(item["message_id"])
        parent = uid(item["parent_id"]) if item["parent_id"] is not None else ""
        role = item["role"]
        sibling = imported.get(parent)
        if (
            role not in {"user", "system"}
            or parent
            and sibling is None
            or role == "system"
            and (not sibling or sibling["role_name"] != "user")
            or role == "user"
            and sibling
            and sibling["role_name"] != "system"
        ):
            raise HistoryError("invalid_parent_or_role")
        ms, edited = milliseconds(item["created_at"]), milliseconds(item["updated_at"])
        if not created <= ms <= edited <= capture_ms:
            raise HistoryError("invalid_timestamp")
        turn = key("legacy-turn", cid, mid) if role == "user" else sibling["turn_key"]
        rec = message(
            cid,
            parent,
            ordinal,
            turn,
            role,
            text(item["content"], MAX_CONTENT),
            optional_string(item["model_name"], 256),
            ms,
        )
        feedback = 0 if item["feedback"] is None else uint(item["feedback"], maximum=2)
        rec.update(
            message_id=mid,
            updated_ms=edited,
            turn_state="LEGACY",
            response_time_s=float(
                seconds(0 if item["response_time"] is None else item["response_time"])
            ),
            feedback_code=feedback,
            feedback_comment=optional_string(item["comment"], 4096),
        )
        imported[mid] = rec
        edges.append(("CH_HAS_MESSAGE", cid, mid))
        if parent:
            edges.append(("CH_REPLIES_TO", mid, parent))
        if tail:
            edges.append(("CH_PREVIOUS", mid, tail))
        tail = mid
    candidates = defaultdict(list)
    owner = row["user_id"]
    for mid, child in imported.items():
        try:
            trace = projected_trace(
                snapshot, owner, child, imported, capture_ms, archive
            )
        except HistoryError as error:
            if error.code == "trace_snapshot_changed":
                raise
            archive.reject("trace", mid, error.code)
        except (ValueError, RecursionError):
            archive.reject("trace", mid, "invalid_trace_json")
        else:
            if trace:
                candidates[trace[0]].append(trace)
    for trace_id, matches in candidates.items():
        if len(matches) != 1:
            for _, summary, _, _ in matches:
                archive.reject(
                    "trace", summary["answer_message_id"], "ambiguous_branch_trace"
                )
            continue
        _, summary, nodes, flag = matches[0]
        traces[trace_id] = summary
        steps.update(nodes)
        imported[summary["answer_message_id"]]["answer_flag"] = flag
        edges.extend(
            [
                ("CH_HAS_TRACE", cid, trace_id),
                ("CH_FOR_QUESTION", trace_id, summary["question_message_id"]),
                ("CH_FOR_MESSAGE", trace_id, summary["answer_message_id"]),
            ]
        )
        edges.extend(("CH_HAS_STEP", trace_id, step_id) for step_id in nodes)
    publication = dict(
        conversation_id=cid,
        owner_key=scope.principal_key,
        graph_key=scope.graph_key,
        graph_name=scope.graph_name,
        display_title="" if deleted else optional_string(row["name"], 512),
        created_ms=created,
        updated_ms=updated,
        deleted_ms=deleted,
        lifecycle_state=states,
        revision_no=1,
        last_seq=len(imported),
        tail_message_id=tail,
        active_trace_id="",
    )
    children = {
        k: v
        for k, v in (
            ("CH_Message", imported),
            ("CH_Trace", traces),
            ("CH_TraceStep", steps),
        )
        if v
    }
    return publication, children, edges
