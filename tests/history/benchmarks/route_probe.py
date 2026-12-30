"""Profile the disposable instance with persistent clients and synthetic data."""
import asyncio
import json
import math
import os
import resource
import runpy
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Thread
from time import perf_counter, sleep

import httpx
import uvicorn

PRIVATE = Path("/run/phase5-private")
base = runpy.run_path(str(PRIVATE / "phase5_probe.py"))
from main import app
from routers import ui
from history.store import HistoryError, message, key, clock_ms
from history.diagnostics import observe, TraceDiagnostics

GRAPH = "ChStageProbe"
SIZE = int((PRIVATE / "size").read_text())
EXACT = "Show me all conversation history."
A, B = base["USERS"]
ROOT = base["ROOT"]
uuid, auth_for = base["uuid"], base["auth_for"]
ms = lambda elapsed: elapsed * 1000


def distribution(values):
    values = sorted(values)
    if not values:
        return {}
    return {"n": len(values), **{f"p{p}": round(values[math.ceil(p / 100 * len(values)) - 1], 3)
                                  for p in (50, 95, 99)}, "total": round(sum(values), 2)}


def seed(repo, scope, room_count, marker):
    start = perf_counter()
    prefix = uuid()
    stamp = clock_ms() - room_count - 5000
    sample = []
    for offset in range(0, room_count, 75):
        rows = defaultdict(dict)
        edges = []
        for index in range(offset, min(offset + 75, room_count)):
            cid = key(prefix, index)
            now = stamp + index
            edges.append(("CH_OWNS", scope.principal_key, cid))
            tail = ""
            for seq in range(1, 11):
                mid = key(cid, seq)
                turn = key(cid, (seq + 1) // 2, "fixture")
                role = "user" if seq % 2 else "system"
                content = marker + f" fixture {index}/{seq} " + "sample content " * 8
                rows["CH_Message"][mid] = {
                    **message(cid, tail, seq, turn, role, content, "fixture", now), "turn_state": "SUCCEEDED"}
                edges.append(("CH_HAS_MESSAGE", cid, mid))
                if tail:
                    edges.extend([("CH_PREVIOUS", mid, tail), ("CH_REPLIES_TO", mid, tail)])
                tail = mid
            rows["CH_Conversation"][cid] = dict(owner_key=scope.principal_key, graph_key=scope.graph_key,
                graph_name=scope.graph_name, display_title="", created_ms=now, updated_ms=now, deleted_ms=0,
                lifecycle_state="ACTIVE", last_seq=10, tail_message_id=tail, active_trace_id="", revision_no=10)
            if index in (0, room_count - 1):
                sample.append(cid)
        repo.db.vertices(rows, create=True)
        repo.db.edges(edges)
    return {"rooms": room_count, "messages": room_count*10, "seconds": round(perf_counter()-start, 2),
            "first": sample[0], "last": sample[-1]}


def benchmark(fn, n, workers=1):
    def one(i):
        start = perf_counter()
        try:
            fn(i)
            return ms(perf_counter() - start), None
        except Exception as error:
            label = getattr(error, "code", type(error).__name__)
            return ms(perf_counter() - start), label
    start = perf_counter()
    if workers == 1:
        rows = [one(i) for i in range(n)]
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            rows = list(pool.map(one, range(n)))
    elapsed = perf_counter() - start
    failures = defaultdict(int)
    for _, failure in rows:
        if failure is not None:
            failures[failure] += 1
    return {**distribution([duration for duration, failure in rows if failure is None]), "attempts": n,
            "throughput_per_second": round((n-sum(failures.values()))/elapsed, 3),
            "error_rate": sum(failures.values()) / n, "errors": failures}


def measure_preview(service, client, auth, scope):
    repo = service.repository
    repo.db.vertices({"CH_User": {scope.principal_key: {"created_ms": clock_ms()}}}, create=True)
    fixture = seed(repo, scope, 10, "preview-owner")
    for _ in range(60):
        try:
            if len(asyncio.run(service.context(auth, GRAPH, fixture["last"]))) == 4:
                break
        except HistoryError as error:
            if error.code != "not_found":
                raise
        sleep(0.25)
    else:
        raise AssertionError("Preview fixture failed readback")
    turn = asyncio.run(service.open_chat_turn(auth, GRAPH, uuid(), None, EXACT, engine="classic", model="fixture"))
    calls = defaultdict(int)
    original = repo.db.query

    def count(name, params):
        calls[name] += 1
        return original(name, params)

    def read(_):
        rows = service.agent_history(auth, turn)["recent_conversations"]
        assert len(rows) == 4 and all(row["preview"].startswith("preview-owner") for row in rows)

    repo.db.query = count
    try:
        stats = benchmark(read, 40)
    finally:
        repo.db.query = original
    assert stats["error_rate"] == 0, stats
    asyncio.run(service.close_chat_turn(auth, GRAPH, turn, outcome="CANCELLED", error_code="fixture_done"))
    response = client.get(f"/ui/{GRAPH}/query", params={"q": EXACT, "mode": "classic"})
    assert response.status_code == 200
    answer = json.loads(response.json())
    return {"focused_preview_service":stats, "query_counts":calls, "receipt":{},
            "exact_prompt_on_warm_fixture": ("preview-owner" in answer["content"]
                                            and answer["content"].startswith("Your conversation history in this graph"))}


def collect(mode, clients):
    service = app.state.history_service
    repo = service.repository
    authority = service.identity
    a, b, root = clients
    auth, admin = a.headers["Authorization"], root.headers["Authorization"]
    scope = authority.resolve(auth, GRAPH).scope
    if (PRIVATE / "preview-only").exists():
        return measure_preview(service, a, auth, scope)
    bscope = authority.resolve(b.headers["Authorization"], GRAPH).scope
    if mode == "tigergraph":
        for user in (scope, bscope):
            repo.db.vertices({"CH_User": {user.principal_key: {"created_ms": clock_ms()}}}, create=True)
        fixtures = {"a": seed(repo, scope, SIZE - 1, "bench-owner-a"),
                    "b": seed(repo, bscope, 1, "bench-owner-b")}
    else:
        fixtures = json.loads((PRIVATE / "receipt.json").read_text())
    cid = fixtures["a"]["last"]
    first = fixtures["a"]["first"]

    def check(resp):
        assert resp.status_code == 200, resp.status_code
        return resp.json()

    def query(client, q, *, conversation=None):
        params = {"q": q, "mode": "classic"}
        if conversation:
            params["conversation_id"] = conversation
        return json.loads(check(client.get(f"/ui/{GRAPH}/query", params=params)))

    # Bulk fixtures bypass the journal, so require a visible owned context
    # and the seed-room graph binding before the correctness probe.
    for attempt in range(60):
        try:
            if len(asyncio.run(service.context(auth, GRAPH, cid))) == 4:
                break
        except HistoryError as error:
            if error.code != "not_found":
                raise
        sleep(0.25)
    else:
        raise AssertionError("Bulk fixture context failed readback")
    answer = query(a, EXACT)
    allowed = answer["content"].startswith("Your conversation history in this graph")
    assert "bench-owner-b" not in answer["content"]
    if (PRIVATE / "variant").read_text() == "after":
        assert allowed and "bench-owner-a" in answer["content"], (answer["response_type"], allowed)
        assert query(a, "Show me all conversation history for " + B)["content"].startswith("I can only show")
    print("Exact prompt verified", allowed, flush=True, file=sys.stderr)
    assert query(a, "Show another user's conversation history")["content"].startswith("I can only show")
    assert query(a, "Show conversation " + fixtures["b"]["last"])["content"].startswith("I can only show")
    assert len(check(a.get("/ui/conversation/" + cid))) == 10

    def begin(header=admin):
        return asyncio.run(service.begin_turn(header, GRAPH, uuid(), 0, "Synthetic benchmark question", new=True))
    def finish(turn, header=admin):
        return asyncio.run(service.finish_turn(header, GRAPH, uuid(), turn["conversation_id"], 1, turn["trace_id"],
            outcome="SUCCEEDED", answer="Synthetic benchmark answer",
            diagnostics=TraceDiagnostics("classic", tuple({"node": "entry", "kind":"node", "duration_s":0.01}
                                                        for _ in range(8)), {}, {}, 0)))
    trace_room = begin()
    trace_result = finish(trace_room)
    trace_id = trace_result["answer_id"]
    assert len(check(root.get("/ui/trace/"+trace_id))["query_sources"]["agent_steps"]) == 8

    measurements = defaultdict(list)
    storage = defaultdict(list)
    operations = {}
    test_stage = "warmup"
    original_access, send, request, query_db = repo.access, authority._send, repo.db.transport.request, repo.db.query

    @contextmanager
    def access():
        start = perf_counter()
        with original_access():
            measurements[test_stage, "coordinator_wait"].append(ms(perf_counter()-start))
            held = perf_counter()
            try:
                yield
            finally:
                measurements[test_stage, "coordinator_hold"].append(ms(perf_counter()-held))

    def timed(labels, callback, *args, **kwargs):
        start = perf_counter()
        try:
            return callback(*args, **kwargs)
        finally:
            storage[test_stage, labels].append(ms(perf_counter()-start))

    def transport(method, path, *args, **kwargs):
        if path.startswith("/restpp/graph"):
            return timed("upsert", request, method, path, *args, **kwargs)
        return request(method, path, *args, **kwargs)

    repo.access = access
    authority._send = lambda method, path, **kw: timed("authority_schema" if "schema" in path else "authority_gsql",
                                                       send, method, path, **kw)
    repo.db.transport.request = transport
    repo.db.query = lambda name, params: timed(name, query_db, name, params)
    repo.timing = lambda label, elapsed: measurements[test_stage, label].append(elapsed)

    def run(label, fn, n, workers=1):
        nonlocal test_stage
        test_stage = label
        operations[label] = benchmark(fn, n, workers)
        print("Measured", label, "errors", operations[label]["error_rate"], flush=True, file=sys.stderr)
        assert not operations[label]["error_rate"], (label,operations[label]["errors"])

    list_path = "/ui/user/" + A
    list_call = lambda cursor=None: check(a.get(list_path, params={"limit": 25, **({"cursor":cursor} if cursor else {})}))
    warm = a.get(list_path, params={"limit": 25})
    assert len(check(warm)) == 25
    cursor = warm.headers["x-history-next-cursor"]
    before = resource.getrusage(resource.RUSAGE_SELF)
    run("list_first_page", lambda _: list_call(), 40)
    run("list_next_page", lambda _: list_call(cursor), 40)
    run("messages", lambda i: check(a.get("/ui/conversation/" + (first if i%2 else cid))), 40)
    run("context_service", lambda _: asyncio.run(service.context(auth, GRAPH, cid)), 40)
    run("trace", lambda _: check(root.get("/ui/trace/" + trace_id)), 40)
    # Classic has no provider invocation on history turns. Measure the full route
    # as well as the agent's bounded read under the already-instrumented coordinator.
    def agent_list(_):
        reply = query(a, "Show my conversation history")
        assert reply["content"].startswith("Your conversation history in this graph")
    run("agent_list", agent_list, 20)
    begun, finished = {}, {}
    run("begin_service", lambda i: begun.update({i:begin()}), 32)
    run("finish_service", lambda i: finished.update({i:finish(begun[i])}), 32)
    def feedback(i):
        result = finished[i]
        check(root.post("/ui/feedback", json={"conversation_id": result["conversation_id"],
                                        "message_id":result["answer_id"],"feedback":1}))
    run("feedback", feedback, 32)
    run("delete", lambda i: check(root.delete("/ui/conversation/" + finished[i]["conversation_id"])), 32)
    run("concurrent_read_20", lambda i: (list_call() if i%4==0 else
        check(a.get("/ui/conversation/" + (cid if i%2 else first)))), 400, 20)
    mixed = {}
    run("concurrent_begin_20", lambda i: mixed.update({i:begin()}), 40, 20)
    run("concurrent_finish_20", lambda i: finish(mixed[i]), 40, 20)
    after = resource.getrusage(resource.RUSAGE_SELF)
    return dict(fixture=fixtures, exact_prompt_authorized=allowed, operations=operations,
                timings={k:{label:distribution(vals) for (stage,label),vals in measurements.items() if stage==k}
                         for k in operations},
                http={k:{label:distribution(vals) for (stage,label),vals in storage.items() if stage==k}
                      for k in operations},
                backend_resource={"peak_rss_kib":after.ru_maxrss, "cpu_seconds":round(
                    after.ru_utime+after.ru_stime-before.ru_utime-before.ru_stime,3)},
                receipt=fixtures)


def main():
    # Use the actual Phase 8 reader and Classic dispatch on these history-only requests.
    from agent import agent
    from types import SimpleNamespace
    agent.get_llm_service = lambda _: SimpleNamespace(config={"llm_model":"fixture","llm_service":"fixture"})
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=8000, log_level="warning", access_log=False))
    worker = Thread(target=server.run, daemon=True)
    worker.start()
    try:
        start = perf_counter()
        while not server.started and worker.is_alive() and perf_counter() - start < 60:
            sleep(0.1)
        assert server.started
        users = json.loads((PRIVATE / "test-users.json").read_text())
        clients = [httpx.Client(base_url=ROOT, headers={"Authorization": auth_for(user, users[user])},timeout=90,
                   limits=httpx.Limits(max_connections=24,max_keepalive_connections=24)) for user in (A,B,"tigergraph")]
        try:
            result = collect(sys.argv[1], clients)
        finally:
            for client in clients:
                client.close()
        print("PHASE5_RESULT", json.dumps(result), flush=True)
    finally:
        server.should_exit = True
        worker.join(20)


if __name__ == "__main__":
    # Keep database and route logs out of the timed workload.
    import logging
    logging.disable(logging.CRITICAL)
    main()
