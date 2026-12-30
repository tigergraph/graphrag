"""Test-only concurrency experiments against the fenced disposable history graph."""
import asyncio
import base64
import json
import math
import os
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Barrier, Event, Lock
from time import perf_counter
from uuid import uuid4

from history import HistoryError, StorageError
from history.db import GraphDB, HttpTransport, token_file
from history.diagnostics import TraceDiagnostics
from history.fence import ProcessFence
from history.repository import TigerGraphHistoryRepository
from history.runtime import HistoryRuntime
from history.service import HistoryService
from routers.ui import _parse_user_roles_detail

PRIVATE = Path("/run/phase5-private")
GRAPH = "ChStageProbe"
OWNERS = ("tigergraph", "phase4_reader_a")
FENCE = os.environ["HISTORY_WRITER_FENCE_FILE"]
DIAGNOSTICS = TraceDiagnostics("classic", tuple(
    {"node": "entry", "kind": "node", "duration_s": 0.01} for _ in range(8)), {}, {}, 0)


def call(method, *args, **kwargs):
    return asyncio.run(method(*args, **kwargs))


def ident():
    return str(uuid4())


def auths():
    users = json.loads((PRIVATE / "test-users.json").read_text())
    return tuple("Basic " + base64.b64encode(f"{name}:{users[name]}".encode()).decode() for name in OWNERS)


def denied(code, function, *args, **kwargs):
    try:
        function(*args, **kwargs)
    except HistoryError as error:
        assert error.code == code, (code, error.code)
    else:
        raise AssertionError(f"Expected {code}")


def distribution(samples):
    values = sorted(samples)
    return {f"p{p}_ms": round(values[math.ceil(len(values)*p/100)-1]*1000, 2) for p in (50,95,99)}


def service_for(lab, room_id, *, new=False):
    if room_id not in lab.rooms:
        assert new
        repository = TigerGraphHistoryRepository(lab.runtime.transport, lab.base.repository.digest_key)
        repository.coordinator.ready = True
        lab.rooms[room_id] = HistoryService(repository, lab.runtime.identity)
    return lab.rooms[room_id]


class Lab:
    def __init__(self, runtime):
        self.runtime, self.base = runtime, runtime.service
        self.rooms = {}
        self.credentials = auths()
        self.scopes = [runtime.identity.resolve(a, GRAPH).scope for a in self.credentials]
        # Preserve the registry's existing serialization even in the room-lock experiment.
        registry = runtime.identity.registry
        read, lock = registry._load, Lock()

        def load():
            with lock:
                return read()

        registry._load = load

    def begin(self, owner=0):
        result = call(self.base.begin_turn, self.credentials[owner], GRAPH, ident(), 0,
                      "Synthetic concurrency question", new=True)
        return {"room": result["conversation_id"], "trace": result["trace_id"],
                "question": result["question_id"], "key": ident(), "owner": owner}

    def finish(self, service, turn):
        return call(service.finish_turn, self.credentials[turn["owner"]], GRAPH, turn["key"],
                    turn["room"], 1, turn["trace"], outcome="SUCCEEDED",
                    answer="Synthetic concurrency answer", diagnostics=DIAGNOSTICS)

    def check(self, turn, result):
        owner = turn["owner"]
        assert result["revision"] == 2 and result["trace_id"] == turn["trace"]
        messages, _ = call(self.base.conversation_history, self.credentials[owner], turn["room"])
        assert [row["message_id"] for row in messages] == [turn["question"], result["answer_id"]]
        scope = self.scopes[owner]
        operation = self.base.repository.receipt(scope, "FINISH", turn["room"], turn["key"])
        assert operation["operation_state"] == "COMMITTED" and not operation["plan_json"]
        trace = self.base.repository.trace(scope, result["answer_id"], trace_allowed=True)
        assert trace["status"] == "ok" and len(trace["steps"]) == 8
        denied("not_found", call, self.base.conversation_history, self.credentials[1-owner], turn["room"])


def wave(lab, strategy, turns, workers):
    repos = [service_for(lab, t["room"], new=True) if strategy == "room" else lab.base for t in turns]
    times = defaultdict(list)
    counts = defaultdict(int)
    peak_pending = 0
    unique = {service.repository for service in repos}
    sample_lock = Lock()
    db = lab.base.repository.db
    targets = {t["room"] for t in turns}

    @contextmanager
    def access(original):
        start = perf_counter()
        with original():
            entered = perf_counter()
            with sample_lock:
                times["coordinator_wait"].append(entered-start)
            try:
                yield
            finally:
                with sample_lock:
                    times["coordinator_hold"].append(perf_counter()-entered)

    def sample_stage(name, elapsed):
        nonlocal peak_pending
        # Derive overlap from successful journal readbacks and receipts, without
        # injecting an additional pending scan into the timed path.
        with sample_lock:
            times[name].append(elapsed/1000)
            if name == "journal_reserve":
                counts["in_progress"] += 1
                peak_pending = max(peak_pending, counts["in_progress"])
            if name == "journal_receipt":
                counts["in_progress"] -= 1

    transport = lab.runtime.transport
    original_request = transport.request

    def request(method, path, *args, **kwargs):
        name = path.split("?",1)[0].rsplit("/",1)[-1]
        with sample_lock:
            counts[name] += 1
        return original_request(method, path, *args, **kwargs)

    previous = [(repo, repo.access, repo.timing) for repo in unique]
    for repo, original, _ in previous:
        repo.access = lambda original=original: access(original)
        repo.timing = sample_stage
    transport.request = request
    start = perf_counter()

    def run(item):
        service, turn = item
        entered = perf_counter()
        result = lab.finish(service, turn)
        ended = perf_counter()
        with sample_lock:
            times["end_to_end"].append(ended-start)
            times["service_latency"].append(ended-entered)
        return result

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(run, zip(repos, turns)))
        seconds = perf_counter()-start
    finally:
        transport.request = original_request
        for repo, original, timing in previous:
            repo.access, repo.timing = original, timing
    assert counts.pop("in_progress") == 0 and len(targets) == len(turns)
    assert db.pending() == []
    for turn, result in zip(turns, results):
        lab.check(turn, result)
    return {"operations":len(results), "workers":workers, "successful_per_second":round(len(results)/seconds,3),
            "wall_seconds":round(seconds,3), "durable_stages_overlapping":peak_pending,
            "round_trips":dict(counts), "timings":{k:distribution(v) for k,v in times.items()}}

def failure_window(lab):
    published, staged = lab.begin(0), lab.begin(1)
    unrelated = lab.begin(0)
    unrelated_result = lab.finish(lab.base, unrelated)
    first = service_for(lab, published["room"], new=True)
    second = service_for(lab, staged["room"], new=True)
    at_visible, at_marker, resume = Event(), Event(), Event()
    trace_was_visible = []
    visible = first.repository._visible_trace

    def interrupted_visibility(*args, **kwargs):
        trace_was_visible.append(visible(*args, **kwargs))
        at_visible.set()
        assert resume.wait(30)
        raise StorageError("Synthetic verifier interruption after drained read")

    def interrupted_materialization(*args, **kwargs):
        at_marker.set()
        assert resume.wait(30)
        raise StorageError("Synthetic materialization interruption after verified marker")

    def fail(service, turn):
        try:
            lab.finish(service, turn)
        except StorageError:
            return
        raise AssertionError("Expected synthetic failure")

    first.repository._visible_trace = interrupted_visibility
    second.repository._materialize = interrupted_materialization
    root, observer = lab.credentials
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            running = [pool.submit(fail, first, published), pool.submit(fail, second, staged)]
            try:
                assert at_visible.wait(20) and at_marker.wait(20)
                rows, _ = call(lab.base.conversation_history, root, published["room"])
                assert len(rows) == 2
                protected = rows[-1]["message_id"]
                denied("not_found", call, lab.base.conversation_history, observer, published["room"])
                denied("not_found", call, lab.base.conversation_history, observer, staged["room"])
                assert protected == rows[1]["message_id"]
                staged_list, _ = call(lab.base.user_history, observer, OWNERS[1], size=100)
                assert staged["room"] not in [row["conversation_id"] for row in staged_list]
                steady, _ = call(lab.base.conversation_history, root, unrelated["room"])
                assert steady[-1]["message_id"] == unrelated_result["answer_id"]
            finally:
                resume.set()
            for job in running:
                job.result()
    finally:
        # No production service bypass is enabled. This process must exit dirty
        # when its strictly isolated parallel experiment leaves prepared records.
        lab.base.repository.coordinator.ready = False
    expected = {
        lab.base.repository.operation_id(lab.scopes[t["owner"]], "FINISH", t["room"], t["key"])
        for t in (published, staged)
    }
    assert set(lab.base.repository.db.pending()) == expected
    assert len(trace_was_visible) == 1
    return {
        "verified_published_message_before_receipt": True,
        "trace_visible_on_first_protected_probe": trace_was_visible[0],
        "writing_room_hidden_from_point_read_and_list": True,
        "unrelated_owner_read_succeeded_under_probe_only_bypass": True,
        "foreign_room_read_denied": True, "durable_prepared_records": len(expected),
        "receipt": {"turns":[published, staged], "operations":sorted(expected)},
    }


def initial():
    with_runtime = HistoryRuntime.start(_parse_user_roles_detail)
    try:
        lab = Lab(with_runtime)
        denied("history_writer_already_active", HistoryRuntime.start, _parse_user_roles_detail)
        # Same number of fresh turns per wave, same credentials and eight steps.
        groups = [[lab.begin(i % 2) for i in range(20)] for _ in range(3)]
        stock = wave(lab, "global", groups[0], 20)
        limited = wave(lab, "global", groups[1], 4)
        prototype = wave(lab, "room", groups[2], 4)
        print("Finish waves complete", file=sys.stderr, flush=True)
        fault = failure_window(lab)
        return {"global_twenty":stock, "global_four":limited, "room_lock_four":prototype,
                "second_writer_rejected":True, "failure_window":fault, "receipt":fault["receipt"]}
    finally:
        with_runtime.close()


def restart():
    state = json.loads((PRIVATE / "receipt.json").read_text())
    expected = set(state["operations"])
    # The original process has exited, all intercepted requests drained, and
    # the host runner confirmed the fence before launching this replacement.
    denied("ambiguous_pending_operations", HistoryRuntime.start, _parse_user_roles_detail)
    denied("history_writer_drain_required", HistoryRuntime.start, _parse_user_roles_detail)
    # Synthetic cleanup only. Hold the same OS fence and restrict repair to
    # the two known fixture IDs. The running application has no such path.
    fence = ProcessFence(FENCE)
    fence.acquire(confirm_drained=True)
    clean = False
    transport = HttpTransport(os.environ["HISTORY_TIGERGRAPH_URL"],
                              lambda: token_file(os.environ["HISTORY_BEARER_FILE"]),
                              ca_file=os.environ["HISTORY_STORAGE_CA_FILE"])
    try:
        repo = TigerGraphHistoryRepository(transport, (PRIVATE / "digest").read_bytes().strip())
        assert set(repo.db.pending()) == expected and len(expected) == 2
        operations = [repo._operation(operation) for operation in sorted(expected)]
        assert len({op["conversation_id"] for op in operations}) == 2
        for op in operations:
            repo._recover(op)
        clean = repo.db.pending() == []
        assert clean
    finally:
        transport.client.close()
        fence.release(clean=clean)
    runtime = HistoryRuntime.start(_parse_user_roles_detail)
    try:
        lab = Lab(runtime)
        for turn in state["turns"]:
            result = lab.finish(lab.base, turn)
            assert result["replayed"] is True
            lab.check(turn, result)
        turn = lab.begin(0)
        owner = lab.credentials[0]
        denied("not_found", call, lab.base.delete_chat, lab.credentials[1], ident(), turn["room"])
        call(lab.base.delete_chat, owner, ident(), turn["room"])
        denied("not_found", lab.finish, lab.base, turn)
        denied("not_found", call, lab.base.conversation_history, owner, turn["room"])
        assert lab.base.repository.db.pending() == []
        return {"stock_restart_with_two_prepared":"ambiguous_pending_operations",
                "dirty_fence_rejected_restart":True, "fixture_operations_repaired":2,
                "idempotent_replay_verified":True, "foreign_delete_denied":True,
                "delete_wins_over_late_finish":True, "pending_after_cleanup":0}
    finally:
        runtime.close()


if __name__ == "__main__":
    result = initial() if sys.argv[1] == "tigergraph" else restart()
    print("PHASE5_RESULT " + json.dumps(result), flush=True)
