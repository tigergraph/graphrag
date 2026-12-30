"""Live synthetic integration suite for the private development ChatHistory graph."""
import json
import statistics
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from uuid import uuid4

HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE.parent / "schema"))
sys.path.insert(0, str(HERE.parent / "graphrag" / "app"))
from verify import accepted, inside, request, token  # noqa: E402
from history import Coordinator, GraphDB, HistoryError, HistoryStore, Scope, StorageError  # noqa: E402

TEST_KEY = b"phase-3b-synthetic-request-digest-key"
STEPS = [{"node": "entry"}, {"node": "generate_answer", "duration_s": 0.12}]


class DockerTransport:
    def __init__(self, bearer, fault=None):
        self.bearer, self.fault, self.dropped, self.mutations = bearer, fault, False, 0

    def request(self, method, path, payload, headers):
        assert method == "POST" and path.startswith(("/restpp/query/ChatHistory/", "/restpp/graph/ChatHistory?"))
        writes = path.startswith("/restpp/graph/")
        self.mutations += writes
        if self.fault == "before_edges" and writes and "edges" in payload:
            self.dropped = True
            raise StorageError("Synthetic lost request before edge batch")
        config = [f'url = "http://127.0.0.1:14240{path}"',
                  'header = "Authorization: Bearer ' + self.bearer + '"',
                  'header = "Content-Type: application/json"',
                  *[f'header = "{k}: {v}"' for k, v in headers.items()],
                  "data-binary = " + json.dumps(json.dumps(payload))]
        wire = inside(["curl", "--silent", "--show-error", "--max-time", "25",
                       "--write-out", "\n%{http_code}", "--config", "-"], "\n".join(config) + "\n")
        raw, _, status = wire.rpartition("\n")
        if self.fault == "after_publish" and writes:
            rooms = payload.get("vertices", {}).get("CH_Conversation", {})
            if any(row.get("lifecycle_state", {}).get("value") == "ACTIVE" for row in rooms.values()):
                self.dropped = True
                raise StorageError("Synthetic discarded publication response")
        return int(status), json.loads(raw)


def credential():
    return token("tigergraph:" + inside(["cat", "/tmp/phase2b-test-admin"]).strip())


def uuid():
    return str(uuid4())


def store(transport, timings=None):
    def observe(stage, milliseconds):
        timings[stage].append(milliseconds)

    client = HistoryStore(GraphDB(transport), Coordinator(), TEST_KEY,
                          timing=observe if timings is not None else None)
    client.recover_pending(writer_fenced=True)
    return client


def denies(code, func, *args, **kwargs):
    try:
        func(*args, **kwargs)
    except HistoryError as exc:
        assert exc.code == code, (exc.code, code)
    else:
        raise AssertionError(f"Expected {code} denial")


def uncertain(func, *args, **kwargs):
    try:
        func(*args, **kwargs)
    except StorageError:
        return
    raise AssertionError("Expected uncertain persistence")


def confirm_baseline(bearer):
    prior = json.loads(inside(["cat", "/tmp/ch-operation-baseline.json"]))
    assert prior["catalog"]["GraphName"] == "ChatHistory" and len(prior["snapshot"]) == 5
    auth = "tigergraph:" + inside(["cat", "/tmp/phase2b-test-admin"]).strip()
    catalog = accepted("Schema catalog", *request("/gsql/v1/schema/graphs/ChatHistory", basic=auth))["results"]
    operation = [row for row in catalog["VertexTypes"] if row["Name"] == "CH_Operation"]
    assert len(operation) == 1 and operation[0]["PrimaryId"]["AttributeName"] == "operation_id"
    assert {**catalog, "VertexTypes": [r for r in catalog["VertexTypes"] if r["Name"] != "CH_Operation"]} == prior["catalog"]
    for kind, baseline in prior["snapshot"].items():
        live = accepted(kind, *request(f"/restpp/graph/ChatHistory/vertices/{kind}", bearer=bearer))
        by_id = {r["v_id"]: r for r in live["results"]}
        assert all(by_id.get(record["v_id"]) == record for record in baseline), kind
    return sum(len(rows) for rows in prior["snapshot"].values())


def verify_history(client, scope):
    elapsed = defaultdict(list)

    def timed(kind, operation, *args, **kwargs):
        started = time.perf_counter()
        result = operation(*args, **kwargs)
        elapsed[kind].append((time.perf_counter() - started) * 1000)
        return result

    outsider, wrong_graph = Scope(uuid(), scope.graph_key), Scope(scope.principal_key, uuid())
    begin_id, finish_id = uuid(), uuid()
    denies("explicit_creation_required", client.begin_turn, scope, uuid(), 0, "no implicit create")
    denies("not_found", client.begin_turn, scope, uuid(), 0, "unknown", conversation_id=uuid())
    first = timed("begin", client.begin_turn, scope, begin_id, 0, "Synthetic first question", new=True)
    cid, tid, qid = first["conversation_id"], first["trace_id"], first["question_id"]
    assert first["status"] == "running" and first["revision"] == 1
    assert client.begin_turn(scope, begin_id, 0, "Synthetic first question", new=True)["replayed"]
    denies("request_conflict", client.begin_turn, scope, begin_id, 0, "different text", new=True)
    denies("revision_conflict", client.begin_turn, scope, uuid(), 0, "stale", conversation_id=cid)
    denies("turn_in_progress", client.begin_turn, scope, uuid(), 1, "busy", conversation_id=cid)
    denies("not_found", client.finish_turn, outsider, uuid(), cid, 1, tid, outcome="SUCCEEDED", answer="foreign")
    denies("turn_mismatch", client.finish_turn, scope, uuid(), cid, 1, uuid(), outcome="SUCCEEDED", answer="wrong turn")
    done = timed("finish", client.finish_turn, scope, finish_id, cid, 1, tid, outcome="SUCCEEDED",
                 answer="Synthetic reply", steps=STEPS)
    assert done["revision"] == 2
    answer_id = done["answer_id"]
    assert client.finish_turn(scope, finish_id, cid, 1, tid, outcome="SUCCEEDED",
                              answer="Synthetic reply", steps=STEPS)["replayed"]
    denies("request_conflict", client.finish_turn, scope, finish_id, cid, 1, tid, outcome="SUCCEEDED",
           answer="Different reply")
    assert [m["attributes"]["Rows.sequence_no"] for m in client.messages(scope, cid)["messages"]] == [1, 2]
    assert len(client.context(scope, cid)["pairs"]) == 1
    assert [s["attributes"]["Steps.step_no"] for s in client.trace(scope, answer_id, trace_allowed=True)["steps"]] == [1, 2]
    assert client.trace(scope, answer_id, trace_allowed=False)["status"] == "forbidden"
    assert client.messages(outsider, cid)["status"] == client.messages(wrong_graph, cid)["status"] == "not_found"
    denies("not_found", client.begin_turn, wrong_graph, uuid(), 2, "wrong graph", conversation_id=cid)
    denies("not_found", client.update_feedback, outsider, uuid(), cid, 2, answer_id, 1)
    denies("not_found", client.update_feedback, scope, uuid(), cid, 2, qid, 1)
    denies("not_found", client.soft_delete, outsider, uuid(), cid, 2)
    denies("not_found", client.begin_turn, scope, uuid(), 2, "missing parent", conversation_id=cid, parent_id=uuid())
    denies("invalid_parent", client.begin_turn, scope, uuid(), 2, "user parent", conversation_id=cid, parent_id=qid)
    vote_request = uuid()
    feedback = timed("feedback", client.update_feedback, scope, vote_request, cid, 2, answer_id, 2, "Synthetic vote")
    assert feedback["revision"] == 3
    assert client.update_feedback(scope, vote_request, cid, 2, answer_id, 2, "Synthetic vote")["replayed"]
    assert client.messages(scope, cid)["messages"][-1]["attributes"]["Rows.feedback_code"] == 2
    other = timed("begin", client.begin_turn, scope, uuid(), 0, "Other synthetic question", new=True)
    denies("not_found", client.begin_turn, scope, uuid(), 3, "cross-conversation parent",
           conversation_id=cid, parent_id=other["question_id"])

    def contender():
        try:
            return timed("begin", client.begin_turn, scope, uuid(), 3, "Concurrent question",
                         conversation_id=cid, parent_id=answer_id)
        except HistoryError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as threads:
        candidates = list(threads.map(lambda _: contender(), range(2)))
    assert candidates.count("revision_conflict") == 1
    live = next(row for row in candidates if isinstance(row, dict))
    failure = timed("finish", client.finish_turn, scope, uuid(), cid, 4, live["trace_id"],
                    outcome="FAILED", error_code="synthetic_error", steps=[{"node": "failure"}])
    assert failure["status"] == "failed" and failure["answer_id"] == ""
    cancelled = timed("finish", client.finish_turn, scope, uuid(), other["conversation_id"], 1,
                      other["trace_id"], outcome="CANCELLED")
    assert cancelled["status"] == "cancelled" and cancelled["answer_id"] == ""
    assert len(client.context(scope, cid)["pairs"]) == 1
    assert client.context(scope, other["conversation_id"])["pairs"] == []
    terminals = client.db.snapshot({"CH_Trace": [live["trace_id"], other["trace_id"]]}).rows["CH_Trace"]
    assert terminals[live["trace_id"]]["trace_state"] == "FAILED"
    assert terminals[other["trace_id"]]["trace_state"] == "CANCELLED"

    waiting = timed("begin", client.begin_turn, scope, uuid(), 5, "Delete race question", conversation_id=cid)
    delete_id = uuid()
    deleted = Event()

    def delete_first():
        result = timed("delete", client.soft_delete, scope, delete_id, cid, 6)
        deleted.set()
        return result

    def finish_late():
        assert deleted.wait(40)
        denies("not_found", client.finish_turn, scope, uuid(), cid, 6, waiting["trace_id"],
               outcome="SUCCEEDED", answer="Late answer")

    with ThreadPoolExecutor(max_workers=2) as threads:
        late = threads.submit(finish_late)
        tombstone = threads.submit(delete_first).result()
        late.result()
    assert tombstone["revision"] == 7 and client.soft_delete(scope, delete_id, cid, 6)["replayed"]
    assert client.messages(scope, cid)["status"] == "not_found"
    denies("not_found", client.begin_turn, scope, uuid(), 7, "cannot reopen", conversation_id=cid)
    assert client.trace(scope, answer_id, trace_allowed=True)["status"] == "not_found"
    receipt = client.db.snapshot({"CH_Operation": [done["operation_id"]]}).row("CH_Operation", done["operation_id"])
    assert receipt["operation_state"] == "COMMITTED" and not receipt["plan_json"]
    print("Turn lifecycle, scope checks, idempotency, ordered reads and serialized deletion passed", flush=True)
    return elapsed


def recovery_case(bearer, fault):
    scope = Scope(uuid(), uuid(), "Synthetic recovery graph")
    transport = DockerTransport(bearer, fault)
    client = store(transport)
    rid = uuid()
    uncertain(client.begin_turn, scope, rid, 0, "Recovery question", new=True)
    assert transport.dropped
    denies("recovery_required", client.list_conversations, scope)
    pending, = client.db.pending()
    op = client.db.snapshot({"CH_Operation": [pending]}).row("CH_Operation", pending)
    conv = client.db.snapshot({"CH_Conversation": [op["conversation_id"]]}).row("CH_Conversation", op["conversation_id"])
    assert conv["lifecycle_state"] == ("WRITING" if fault == "before_edges" else "ACTIVE")
    if fault == "before_edges":
        raw = client.db.query("ch_get_messages", dict(principal_key=scope.principal_key,
                              graph_keys=[scope.graph_key], conversation_id=op["conversation_id"]))
        assert raw["status"] == "not_found" and not raw["messages"]
    transport = DockerTransport(bearer)
    fresh = store(transport)
    if fault == "after_publish":
        assert transport.mutations == 1
    result = fresh.begin_turn(scope, rid, 0, "Recovery question", new=True)
    assert result["replayed"] and result["revision"] == 1 and result["operation_id"] == pending
    assert len(fresh.messages(scope, result["conversation_id"])["messages"]) == 1
    print(f"Recovered {fault} with the graph journal", flush=True)
    return {"fault": fault, "observed_state": conv["lifecycle_state"],
            "recovery_mutation_requests": transport.mutations, "replayed": True}


def main():
    bearer = credential()
    count = confirm_baseline(bearer)
    timings = defaultdict(list)
    totals = verify_history(store(DockerTransport(bearer), timings), Scope(uuid(), uuid(), "Synthetic graph"))
    recovery = [recovery_case(bearer, fault) for fault in ("before_edges", "after_publish")]
    assert confirm_baseline(bearer) == count
    samples = {"operation_totals": totals, "stages": timings}
    results = {"samples_ms": samples, "recovery": recovery, "baseline_vertices_preserved": count,
               "median_ms": {group: {name: round(statistics.median(vals), 2) for name, vals in metrics.items()}
                             for group, metrics in samples.items()}}
    (HERE / "write-results.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(results["median_ms"]), flush=True)


def restart_fixture(mode):
    bearer = credential()
    if mode == "prepare-restart":
        scope = Scope(uuid(), uuid(), "Synthetic restart graph")
        transport = DockerTransport(bearer, "before_edges")
        client = store(transport)
        uncertain(client.begin_turn, scope, uuid(), 0, "Synthetic restart question", new=True)
        assert transport.dropped
        pending, = client.db.pending()
        print(json.dumps({"prepared_operation": pending}))
        return
    client = HistoryStore(GraphDB(DockerTransport(bearer)), Coordinator(), TEST_KEY)
    pending, = client.db.pending()
    result = client.recover_pending(writer_fenced=True)
    assert result["operation_id"] == pending and result["revision"] == 1
    receipt = client.db.snapshot({"CH_Operation": [pending]}).row("CH_Operation", pending)
    assert receipt["operation_state"] == "COMMITTED" and receipt["plan_json"] == ""
    assert len(client.messages(Scope(receipt["principal_key"], receipt["graph_key"]),
                               result["conversation_id"])["messages"]) == 1
    info = {"result": result, "discovered_by_fresh_process": True, "completed_plan_cleared": True,
            "baseline_vertices_preserved": confirm_baseline(bearer)}
    (HERE / "write-restart-results.json").write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(info))


if __name__ == "__main__":
    if len(sys.argv) == 1:
        main()
    elif sys.argv[1] in {"prepare-restart", "resume-restart"}:
        restart_fixture(sys.argv[1])
    else:
        raise SystemExit("Unexpected probe command")
