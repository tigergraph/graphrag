"""Test the installed-query commit boundary on the synthetic ChWriteProbe graph."""

import json
import sys
import time
from pathlib import Path
from uuid import uuid4

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "schema"))
from verify import accepted, inside, token  # noqa: E402


GRAPH = "/restpp/graph/ChWriteProbe"
QUERY = "/restpp/query/ChWriteProbe/"


def call(path, bearer, *, payload=None, atomic=False):
    options = [
        f'url = "http://127.0.0.1:14240{path}"',
        'header = "Authorization: Bearer ' + bearer + '"',
    ]
    if atomic:
        options.append('header = "gsql-atomic-level: atomic"')
    if payload is not None:
        options += ['header = "Content-Type: application/json"',
                    "data-binary = " + json.dumps(json.dumps(payload))]
    wire = inside(
        ["curl", "--silent", "--show-error", "--max-time", "30",
         "--write-out", "\n%{http_code}", "--config", "-"],
        "\n".join(options) + "\n",
    )
    raw, _, status = wire.rpartition("\n")
    return int(status), json.loads(raw)


def read(bearer, owner):
    result = accepted("Read-committed fixture lookup", *call(
        QUERY + "ch_probe_read", bearer, payload={"owner_id": owner, "read_committed": True}
    ))["results"][0]
    return {
        "owner_marker": result["owners"][0]["attributes"]["Owners.created_ms"],
        **{key: result[key] for key in ("conversations", "messages", "traces")},
    }


def direct_snapshot(bearer, ids):
    snapshot = {}
    for kind, ident in ids.items():
        status, body = call(f"{GRAPH}/vertices/{kind}/{ident}", bearer)
        assert status == 200, (kind, status, body.get("code"))
        if body.get("error") is True:
            message = body.get("message", "")
            assert (
                body.get("code") == "601" and "not a valid vertex id" in message
                or body.get("code") == "REST-30000" and "does not exist" in message
            ), (kind, body.get("code"), message)
            snapshot[kind] = None
        else:
            assert body.get("error") is False and len(body.get("results", [])) <= 1, kind
            snapshot[kind] = body["results"][0]["attributes"] if body["results"] else None
    return snapshot


def step_ids(bearer):
    rows = accepted("Read synthetic step IDs", *call(f"{GRAPH}/vertices/CH_TraceStep", bearer))
    return {row["v_id"] for row in rows["results"]}


def run(bearer, mode, atomic=False, fault_id=""):
    owner, conversation, question, trace = (str(uuid4()) for _ in range(4))
    ids = {"CH_User": owner, "CH_Conversation": conversation,
           "CH_Message": question, "CH_Trace": trace}
    accepted("Seed preexisting fixture owner", *call(
        GRAPH, bearer, atomic=True, payload={"vertices": {
            "CH_User": {owner: {"created_ms": {"value": 1}}},
        }}
    ))
    baseline = {"owner_marker": 1, "conversations": 0, "messages": 0, "traces": 0}
    assert read(bearer, owner) == baseline
    prior_steps = step_ids(bearer) if mode == "bad_primary_id" else set()

    start = time.monotonic()
    status, response = call(QUERY + "ch_probe_mutation", bearer, atomic=atomic, payload={
        "owner_id": owner, "conversation_id": conversation, "question_id": question,
        "trace_id": trace, "mode": mode, "fault_id": fault_id, "read_committed": True,
    })
    written_ms = round((time.monotonic() - start) * 1000)
    immediate = read(bearer, owner)
    read_ms = round((time.monotonic() - start) * 1000) - written_ms
    objects = direct_snapshot(bearer, ids)
    time.sleep(1)
    delayed = read(bearer, owner)
    later_objects = direct_snapshot(bearer, ids)
    edge_types = {}
    for kind, ident in ids.items():
        if later_objects[kind] is not None:
            edges = accepted("Read persisted fixture edges", *call(
                f"{GRAPH}/edges/{kind}/{ident}", bearer,
            ))["results"]
            edge_types[kind] = sorted(edge["e_type"] for edge in edges)
    implicit_parent = None
    if mode == "missing_edge":
        implicit_parent = direct_snapshot(bearer, {"CH_Message": question + "-absent"})["CH_Message"]
    new_steps = step_ids(bearer) - prior_steps if mode == "bad_primary_id" else set()
    report = {"mode": mode, "atomic_header": atomic, "fault_id_bytes": len(fault_id),
              "http_status": status,
              "engine_error": response.get("error"), "engine_code": response.get("code"),
              "engine_message": str(response.get("message", ""))[:240],
              "write_ms": written_ms, "first_read_ms": read_ms,
              "immediate": immediate, "delayed": delayed,
              "immediate_objects": {k: v is not None for k, v in objects.items()},
              "delayed_objects": {k: v is not None for k, v in later_objects.items()},
              "edge_types": edge_types, "implicit_parent": implicit_parent,
              "new_step_id_lengths": sorted(len(step) for step in new_steps), "fixture_owner": owner}
    print(json.dumps(report), flush=True)
    return report


def main():
    admin = "tigergraph:" + inside(["cat", "/tmp/phase2b-test-admin"]).strip()
    bearer = token(admin)
    scenarios = [("commit", False, ""), ("abort", False, ""), ("abort", True, ""),
                 ("missing_edge", True, ""), ("bad_primary_id", True, ""),
                 ("bad_primary_id", True, "p" * 16385)]
    reports = [run(bearer, mode, atomic, fault_id) for mode, atomic, fault_id in scenarios]
    Path(__file__).with_name("atomicity-results.json").write_text(
        json.dumps(reports, indent=2) + "\n", encoding="utf-8",
    )
    success = reports[0]
    aborts = [row for row in reports if row["mode"] in {"abort", "bad_primary_id"}]
    assert success["engine_error"] is False
    committed = {"owner_marker": 2, "conversations": 1, "messages": 1, "traces": 1}
    assert success["immediate"] == success["delayed"] == committed
    assert success["edge_types"] == {
        "CH_User": ["CH_OWNS"], "CH_Conversation": ["CH_HAS_MESSAGE", "CH_HAS_TRACE", "CH_OWNED_BY"],
        "CH_Message": ["CH_IN_CONVERSATION", "CH_QUESTION_TRACE"], "CH_Trace": ["CH_FOR_QUESTION", "CH_TRACE_OF"],
    }
    original = {"owner_marker": 1, "conversations": 0, "messages": 0, "traces": 0}
    for result in aborts:
        assert result["engine_error"] is True, result
        assert result["immediate"] == result["delayed"] == original, result
        assert result["immediate_objects"] == result["delayed_objects"] == {
            "CH_User": True, "CH_Conversation": False, "CH_Message": False, "CH_Trace": False,
        }, result
        assert result["edge_types"] == {"CH_User": []}, result
        assert not result["new_step_id_lengths"], result
    print("Commit, immediate read-back and rollback checks passed")


if __name__ == "__main__":
    main()
