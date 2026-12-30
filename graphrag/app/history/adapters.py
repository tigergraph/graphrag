"""Project internal graph rows into the existing GraphRAG history formats."""

import json
from datetime import datetime, timezone

from .db import StorageError
from .diagnostics import SCHEMA_VERSION
from .store import HistoryError


def checked(result):
    status = result.get("status", "inconsistent_data")
    if status in {"not_found", "forbidden", "invalid_argument"}:
        raise HistoryError(status)
    if status != "ok":
        raise StorageError("History query did not return a valid result")
    return result


def attributes(vertex, alias):
    prefix = alias + "."
    try:
        return {key[len(prefix):]: value for key, value in vertex["attributes"].items()
                if key.startswith(prefix)}
    except (KeyError, AttributeError):
        raise StorageError("History projection is malformed") from None


def timestamp(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def json_value(raw):
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        raise StorageError("Stored history JSON is malformed") from None


def model_dates(row):
    return {"id": None, "create_ts": timestamp(row["created_ms"]),
            "update_ts": timestamp(row["updated_ms"]), "delete_ts": None}


def conversations(result, username):
    checked(result)
    rows = [attributes(vertex, "Rows") for vertex in result["conversations"]]
    output = [{**model_dates(row), "user_id": username, "conversation_id": row["conversation_id"],
               "name": row["display_title"]} for row in rows]
    boundary = None
    if result["has_more"] and rows:
        boundary = {"before_updated_ms": rows[-1]["updated_ms"], "before_id": rows[-1]["conversation_id"]}
    return {"records": output, "next": boundary}


def messages(result):
    checked(result)
    rows = [attributes(vertex, "Rows") for vertex in result["messages"]]
    output = [message(row) for row in rows]
    boundary = {"before_id": result["next_before_id"]} if result["has_more"] else None
    return {"records": output, "next": boundary}


def message(row):
    return {**model_dates(row), "conversation_id": row["conversation_id"],
            "message_id": row["message_id"], "parent_id": row["parent_id"] or None,
            "model": row["model_name"], "content": row["content_text"], "role": row["role_name"],
            "response_time": row["response_time_s"], "feedback": row["feedback_code"],
            "comment": row["feedback_comment"], "response_type": row["response_kind"] or None,
            "answered_question": None if row["answer_flag"] < 0 else bool(row["answer_flag"]),
            "query_sources": json_value(row["sources_json"])}


def context(result):
    checked(result)
    return [{"query": row["query_text"], "response": row["response_text"],
             "create_ts": timestamp(row["create_ms"]), "update_ts": timestamp(row["update_ms"])}
            for row in result["pairs"]]


def trace(result, username, *, protected=False):
    checked(result)
    summary, = result["trace"]
    question, = result["question"]
    info, q = attributes(summary, "Traces"), attributes(question, "Questions")
    a = attributes(result["answer"][0], "Answers") if result["answer"] else None
    expose_diagnostics = not protected or info["format_version"] == SCHEMA_VERSION
    data = json_value(info["metadata_json"]) if expose_diagnostics else {}
    if not isinstance(data, dict):
        raise StorageError("Stored trace metadata is malformed")
    steps = [attributes(vertex, "Steps") for vertex in result["steps"]] if expose_diagnostics else []
    data["agent_steps"] = [
        {"node": step["node_name"], "kind": step["step_kind"], "duration_s": step["duration_s"],
         "input": json_value(step["input_json"]), "output": json_value(step["output_json"]),
         "usage": json_value(step["usage_json"]), "is_truncated": step["is_truncated"]}
        for step in steps
    ]
    if protected:
        if expose_diagnostics and (ordinals := data.get("retrieval", {}).get("selected_ordinals")):
            data["reasoning"] = [f"* Source {i}" for i in ordinals]
        data.update(trace_status=info["trace_state"], is_truncated=info["is_truncated"],
                    kept_steps=info["kept_steps"], omitted_steps=info["omitted_steps"])
    return {"message_id": a["message_id"] if a else q["message_id"], "conversation_id": info["conversation_id"],
            "username": username, "user_query": q["content_text"], "natural_language_response": a["content_text"] if a else "",
            "response_time": info["latency_s"] if protected or not a else a["response_time_s"],
            "response_type": (a["response_kind"] or None) if a else None,
            "answered_question": None if not a or a["answer_flag"] < 0 else bool(a["answer_flag"]),
            "query_sources": data, "timestamp": info["finished_ms"] / 1000,
            "error": (info["error_code"] or None) if expose_diagnostics else (
                info["error_code"] if info["error_code"] in {"agent_failed", "caller_disconnected",
                                                            "interrupted", "conversation_deleted"} else None)}
