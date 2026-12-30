"""Real route, GSQL cleanup, staged publication and drained restart probes."""
import asyncio
import json
import logging
import os
import runpy
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Lock, Thread

import httpx
import uvicorn

PRIVATE = Path("/run/phase5-private")
os.environ.update(HISTORY_TRACE_RETENTION_SECONDS="120", HISTORY_DELETE_GRACE_SECONDS="3600",
                  HISTORY_CLEANUP_BATCH_SIZE="2")
p = runpy.run_path(str(PRIVATE / "phase5_probe.py"))
app, ui, GRAPH = p["app"], p["ui"], p["GRAPH"]
check, path_read, query = p["assert_code"], p["conversation"], p["query"]
uuid, auth_for = p["uuid"], p["auth_for"]
from history import HistoryError, StorageError
from history.diagnostics import TraceDiagnostics
from history.runtime import run_maintenance
from history.store import clock_ms

DIAGNOSTICS = TraceDiagnostics("classic", tuple(
    {"node": "entry", "kind": "node", "duration_s": 0.01} for _ in range(5)), {}, {}, 0)
MODEL_STARTED, RELEASE_MODEL = Event(), Event()
STORAGE_STARTED, RELEASE_STORAGE = Event(), Event()


def call(method, *args, **kwargs):
    return asyncio.run(method(*args, **kwargs))


def service():
    return app.state.history_service


def maint():
    return app.state.history_maintenance


def auth(client):
    return client.headers["Authorization"]


def trace_path(message):
    return "/ui/trace/" + message


def read(repo, kind, ident):
    with repo.access():
        return repo.db.snapshot({kind:[ident]}).row(kind, ident)


def step_ids(trace_id):
    return [f"{trace_id}/{ordinal}" for ordinal in range(1, 6)]


def finish(client, turn, *, outcome="SUCCEEDED"):
    return call(service().close_chat_turn, auth(client), GRAPH, turn, outcome=outcome,
                answer="Synthetic answer" if outcome == "SUCCEEDED" else None, diagnostics=DIAGNOSTICS)


def begin(client, cid=None, request_id=None):
    return call(service().open_chat_turn, auth(client), GRAPH, request_id or uuid(), cid,
                "Synthetic turn", engine="classic", model="fixture")


def readiness(repo, kind, ident, changes):
    with repo.access():
        repo.db.vertices({kind:{ident:changes}}, atomic=True)
        repo._wait(lambda: all(repo.db.snapshot({kind:[ident]}).row(kind, ident).get(k) == v
                               for k,v in changes.items()))


def batch(policy, key):
    return maint().batch(policy, principal_key=key)


def denied(code, method, *args, **kwargs):
    try:
        method(*args, **kwargs)
    except HistoryError as error:
        assert error.code == code, (code, error.code)
    else:
        raise AssertionError("Expected history denial")


async def model(agent, question, history, graph, socket, **kwargs):
    if question == "accepted before overload":
        MODEL_STARTED.set()
        while not RELEASE_MODEL.is_set():
            await asyncio.sleep(.01)
    return await p["answer"](agent, question, history, graph, socket, **kwargs)


def overload(a, b, reference):
    svc = service()
    repo = svc.repository
    accepted_key = uuid()
    rejected_key = uuid()
    scope = svc.identity.resolve(auth(a), GRAPH).scope
    reserved = repo.new_conversation_id(scope, rejected_key)
    blocker = svc.identity.authenticate
    foreground = svc.admission.foreground
    completion = svc.admission.complete
    four, finishing = Event(), Event()
    lock = Lock()
    admitted = 0

    @contextmanager
    def foreground_count():
        nonlocal admitted
        with foreground():
            with lock:
                admitted += 1
                if admitted == 4:
                    four.set()
            try:
                yield
            finally:
                with lock:
                    admitted -= 1

    def hold_storage(header):
        STORAGE_STARTED.set()
        assert RELEASE_STORAGE.wait(20)
        return blocker(header)

    async def completion_notice(fn):
        finishing.set()
        return await completion(fn)

    def accepted():
        return query(a, "accepted before overload", request_id=accepted_key)

    with ThreadPoolExecutor(max_workers=6) as pool:
        job = pool.submit(accepted)
        try:
            assert MODEL_STARTED.wait(20)
            svc.identity.authenticate = hold_storage
            svc.admission.foreground = foreground_count
            svc.admission.complete = completion_notice
            reads = [pool.submit(path_read, b, reference) for _ in range(4)]
            assert STORAGE_STARTED.wait(15) and four.wait(15)
            response = a.get(f"/ui/{GRAPH}/query", params={"q":"rejected before graph mutation"},
                             headers={"Idempotency-Key":rejected_key})
            check(response, 503)
            assert response.headers["Retry-After"] == "1"
            assert batch("expired", scope.principal_key) == "busy"
            RELEASE_MODEL.set()
            assert finishing.wait(10)
            RELEASE_STORAGE.set()
            accepted_answer = job.result(25)
            for read_job in reads:
                read_job.result(25)
        finally:
            RELEASE_MODEL.set()
            RELEASE_STORAGE.set()
            svc.identity.authenticate = blocker
            svc.admission.foreground = foreground
            svc.admission.complete = completion
    assert read(repo, "CH_Conversation", reserved) is None
    assert query(a, "accepted before overload", request_id=accepted_key) == accepted_answer
    replayed = query(a, "rejected before graph mutation", request_id=rejected_key)
    assert replayed["conversation_id"] == reserved
    # Four admitted model turns also reserve their completion path.
    active = [begin(a) for _ in range(4)]
    try:
        denied("overloaded", begin, a)
    finally:
        for turn in active:
            finish(a, turn, outcome="CANCELLED")
    return {"four_storage_slots":True, "overflow_status":503, "retry_after":"1",
            "completion_lane_used_while_all_slots_admitted":True, "accepted_replay":True,
            "rejected_request_retry":True, "active_turn_cap":4, "cleanup_yielded":True}


def initial(a, b):
    svc = service()
    repo = svc.repository
    root = svc.identity.resolve(auth(a), GRAPH).scope
    principal = root.principal_key
    scope_b = svc.identity.resolve(auth(b), GRAPH).scope
    graceful = begin(a)
    graceful_answer = finish(a, graceful)
    check(a.delete("/ui/conversation/" + graceful.conversation_id))
    assert batch("deleted", principal) == "idle"
    assert read(repo, "CH_Message", graceful_answer["answer_id"])

    first = begin(a)
    old = finish(a, first)
    trace = read(repo, "CH_Trace", first.trace_id)
    assert trace["expires_ms"] - trace["finished_ms"] == 120000
    check(a.get(trace_path(old["answer_id"])))
    check(b.get(trace_path(old["answer_id"])), 403)
    active = begin(a, first.conversation_id)
    readiness(repo, "CH_Trace", first.trace_id, {"expires_ms":clock_ms()-30000})
    check(a.get(trace_path(old["answer_id"])), 404)
    assert batch("expired", principal) == "idle"
    assert read(repo, "CH_Trace", first.trace_id)
    new = finish(a, active)
    check(a.get(trace_path(new["answer_id"])))
    # Recheck the candidate before writes. Mismatched ID sets permit no deletion.
    mismatch = repo.db.query("ch_retention", {
        "policy":"expired","grace_ms":0,"batch_size":2,"expected_ids":[uuid()],
        "principal_filter":principal,"apply_batch":True,"read_committed":True,
    })
    assert mismatch["status"] == "changed"
    assert all(read(repo, "CH_TraceStep", step) for step in step_ids(first.trace_id))
    assert batch("expired", principal) == "removed"
    remaining = [step for step in step_ids(first.trace_id) if read(repo, "CH_TraceStep", step)]
    assert len(remaining) == 3 and read(repo, "CH_Trace", first.trace_id)
    assert all(read(repo, "CH_Message", mid) for mid in (first.question_id, old["answer_id"]))

    deleted_key, delete_key = uuid(), uuid()
    deleted = query(a, "Synthetic deleted replay", request_id=deleted_key)
    cid = deleted["conversation_id"]
    racing = begin(a, cid)
    check(b.delete("/ui/conversation/" + cid), 404)
    check(a.delete("/ui/conversation/" + cid, headers={"Idempotency-Key":delete_key}))
    denied("not_found", finish, a, racing)
    assert read(repo, "CH_Trace", racing.trace_id)["trace_state"] == "CANCELLED"
    now = clock_ms()-7200000
    readiness(repo, "CH_Conversation", cid, {"deleted_ms":now})
    foreign = begin(b)
    foreign_answer = finish(b, foreign)
    result = overload(a, b, foreign.conversation_id)

    # Drop a drained response from normal journal reservation and prove both
    # the application and installed GSQL refuse to start cleanup while pending.
    request = repo.db.transport.request
    seen_pending = []
    def lose_reserve(method, path, payload, headers):
        response = request(method, path, payload, headers)
        rows = (payload or {}).get("vertices", {}).get("CH_Operation", {})
        if any(attrs.get("operation_state", {}).get("value") == "PREPARED" for attrs in rows.values()):
            assert response[0] == 200 and response[1]["error"] is False
            seen_pending.extend(rows)
            raise StorageError("Synthetic drained journal response")
        return response
    repo.db.transport.request = lose_reserve
    try:
        try:
            begin(a)
        except StorageError:
            pass
        else:
            raise AssertionError("Expected lost reservation response")
    finally:
        repo.db.transport.request = request
    assert repo.db.pending() == seen_pending and len(seen_pending) == 1
    assert batch("expired", principal) == "unavailable"
    assert repo.db.query("ch_retention", dict(policy="deleted", grace_ms=0,batch_size=2,
           expected_ids=[], principal_filter=principal))["status"] == "pending"
    assert read(repo, "CH_Trace", racing.trace_id)
    assert repo.recover_pending(writer_fenced=True)["status"] == "running"

    # Discard a known, drained cleanup acknowledgement after TigerGraph applies it.
    original = repo.db.query
    removed = []
    def lose_cleanup(name, params):
        response = original(name, params)
        if name == "ch_retention" and params.get("apply_batch"):
            assert response["status"] == "submitted"
            removed.extend(response["ids"])
            raise StorageError("Synthetic drained cleanup response")
        return response
    repo.db.query = lose_cleanup
    try:
        try:
            batch("expired", principal)
        except StorageError:
            pass
        else:
            raise AssertionError("Expected interrupted cleanup")
    finally:
        repo.db.query = original
    assert len(removed) == 2
    assert not repo.coordinator.ready and repo.db.pending() == []
    check(a.get("/ui/conversation/" + first.conversation_id), 503)
    metrics = check(a.get("/metrics")).text
    assert 'graphrag_history_cleanup_batches_total{kind="expired",outcome="failure"} 1.0' in metrics
    assert 'graphrag_history_admission_rejections_total{resource="storage"} 1.0' in metrics
    assert "graphrag_history_queue_wait_seconds_count" in metrics
    assert "graphrag_history_pending_operations -1.0" in metrics
    assert not any(secret in metrics for secret in (auth(a), principal, cid, first.trace_id))
    return {"retention_ms":120000, "expiry_enforced_before_purge":True, "active_turn_preserved":True,
            "grace_period_preserved":True, "batch_limit":2, "mismatched_deletion_rejected":True,
            "pending_guard_verified":True, "cleanup_ack_lost":True, "failure_blocked_service":True,
            "overload": result, "metrics_verified":True,
            "receipt": {"principal":principal, "foreign_principal":scope_b.principal_key,
                        "foreign_room":foreign.conversation_id,"foreign_message":foreign_answer["answer_id"],
                        "expired_trace":first.trace_id, "expired_message":old["answer_id"],
                        "active_room":first.conversation_id, "old_question":first.question_id,
                        "new_message":new["answer_id"], "young_deleted":graceful.conversation_id,
                        "young_message":graceful_answer["answer_id"],
                        "deleted_room":cid,"deleted_message":deleted["message_id"],"deleted_question":deleted["parent_id"],
                        "race_question":racing.question_id, "race_trace":racing.trace_id,
                        "deleted_key":deleted_key,"delete_key":delete_key,"lost_batch":removed}}

def restart(a, b):
    from types import SimpleNamespace
    expected = json.loads((PRIVATE / "receipt.json").read_text())
    repo = service().repository
    principal = expected["principal"]
    assert all(read(repo, "CH_TraceStep", step) is None for step in expected["lost_batch"])
    assert read(repo, "CH_Trace", expected["expired_trace"])
    assert sum(read(repo, "CH_TraceStep", step) is not None for step in step_ids(expected["expired_trace"])) == 1

    async def tick_once():
        stopping = asyncio.Event()
        loop = asyncio.get_running_loop()
        tick = []
        def scoped_batch(policy):
            tick.append((policy, batch(policy, principal)))
            if policy == "deleted":
                loop.call_soon_threadsafe(stopping.set)
        await asyncio.wait_for(run_maintenance(SimpleNamespace(
            maintenance=SimpleNamespace(batch=scoped_batch), maintenance_interval=0.01), stopping), 45)
        return dict(tick)
    assert call(tick_once) == {"expired":"removed","deleted":"removed"}

    def drain(policy):
        completed, stalls = 0, 0
        for _ in range(80):
            result = batch(policy, principal)
            if result == "idle":
                return completed
            if result in {"blocked", "changed"}:
                stalls += 1
                if stalls > 24:
                    kind, ident = ("CH_Trace", expected["expired_trace"]) if policy == "expired" else (
                        "CH_Conversation", expected["deleted_room"])
                    row = read(repo, kind, ident)
                    raise AssertionError((policy, result, row is not None,
                                          {key: (read(repo, "CH_TraceStep", key) is not None)
                                           for key in step_ids(expected["expired_trace"])}))
                time.sleep(.25)
                continue
            assert result == "removed", (policy, result)
            completed += 1
        raise AssertionError("Cleanup failed to converge")

    expired_batches = drain("expired")
    deleted_batches = drain("deleted")
    assert expired_batches >= 1 and deleted_batches >= 1
    assert batch("expired", principal) == batch("deleted", principal) == "idle"
    assert read(repo, "CH_Trace", expected["expired_trace"]) is None
    assert all(read(repo, "CH_TraceStep", step) is None for step in step_ids(expected["expired_trace"]))
    messages = path_read(a, expected["active_room"]).json()
    assert {expected["old_question"], expected["expired_message"], expected["new_message"]}.issubset(
        {row["message_id"] for row in messages})
    check(a.get(trace_path(expected["expired_message"])), 404)
    assert read(repo, "CH_Trace", expected["race_trace"]) is None
    for mid in ("deleted_question", "deleted_message", "race_question"):
        assert read(repo, "CH_Message", expected[mid]) is None
    assert read(repo, "CH_Message", expected["young_message"])
    assert path_read(b, expected["foreign_room"]).json()[-1]["message_id"] == expected["foreign_message"]

    scope = service().identity.resolve(auth(a), GRAPH).scope
    cid = expected["deleted_room"]
    tombstone = read(repo, "CH_Conversation", cid)
    assert tombstone["lifecycle_state"] == "DELETED" and tombstone["active_trace_id"] == ""
    for action, room, key in (("BEGIN", None, expected["deleted_key"]), ("DELETE", cid, expected["delete_key"])):
        receipt = repo.receipt(scope, action, room, key)
        assert receipt["operation_state"] == "COMMITTED" and not receipt["plan_json"]
    query(a, "Synthetic deleted replay", request_id=expected["deleted_key"], status=404)
    check(a.delete("/ui/conversation/" + cid, headers={"Idempotency-Key":expected["delete_key"]}))
    path_read(a, cid, 404)
    assert repo.db.pending() == []
    metrics = check(a.get("/metrics")).text
    assert "graphrag_history_pending_operations 0.0" in metrics
    assert 'graphrag_history_cleanup_vertices_total{kind="CH_Trace"}' in metrics
    assert 'graphrag_history_cleanup_vertices_total{kind="CH_Message"}' in metrics
    return {"scheduled_batches":True, "resumed_expired_batches_after_tick":expired_batches,
            "resumed_deleted_batches_after_tick":deleted_batches, "messages_survived_expiry":True,
            "completed_tombstone_and_receipts_kept":True, "late_create_denied":True,
            "late_delete_replayed":True,"retry_no_op":True,"grace_and_other_owner_preserved":True}


def main():
    logging.disable(logging.CRITICAL)
    ui._chat_agent = p["example_agent"]
    ui.run_agent = model
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=8000, ws="websockets-sansio",
                                          log_level="warning", access_log=False))
    worker = Thread(target=server.run, daemon=True)
    worker.start()
    try:
        deadline = time.monotonic() + 45
        while not server.started and worker.is_alive() and time.monotonic() < deadline:
            time.sleep(.1)
        assert server.started
        users = json.loads((PRIVATE / "test-users.json").read_text())

        def client(name):
            return httpx.Client(base_url=p["ROOT"], headers={"Authorization":auth_for(name, users[name])},timeout=70)

        with client("tigergraph") as a, client(p["USERS"][0]) as b:
            action = sys.argv[1]
            if action == "legacy":
                check(a.post("/ui/ui-login"))
                result = p["legacy"](a, b)
            else:
                check(a.post("/ui/ui-login"))
                check(b.post("/ui/ui-login"))
                result = initial(a,b) if action == "tigergraph" else restart(a,b)
                assert not list(Path(ui.TRACE_LOGS_DIR).glob("*.json"))
        print("PHASE5_RESULT " + json.dumps(result), flush=True)
    finally:
        server.should_exit = True
        worker.join(25)
        assert not worker.is_alive()


if __name__ == "__main__":
    main()
