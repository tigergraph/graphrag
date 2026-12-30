"""Exercise the installed trace protocol through the real HTTP and WS routes."""

import asyncio
import base64
import json
import os
import sys
import time
import traceback
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from uuid import uuid4

import certifi
import httpx
import uvicorn
from langchain_core.messages import AIMessage
from websockets.sync.client import connect

PRIVATE = Path("/run/phase5-private")
bundle = Path("/tmp/probe-ca.pem")
bundle.write_bytes(Path(certifi.where()).read_bytes() + b"\n" + (PRIVATE / "ca.pem").read_bytes())
os.environ["REQUESTS_CA_BUNDLE"] = str(bundle)

from agent import agent as classic
from agent import agentic_graph as planned
from agent import agentic_react as reactive
from agent.Q import DONE, Q
from common.llm_services.base_llm import get_collected_usage, reset_usage_collection, start_usage_collection
from common.py_schemas import GraphRAGResponse, Plan, PlanStep
from history import StorageError
from history.store import clock_ms
from main import app
from routers import ui
from tools import tool_registry

URL = "http://127.0.0.1:8000"
GRAPH = "ChStageProbe"
ADMIN, READER = "tigergraph", "phase4_reader_a"
QUESTION = "Synthetic execution check"
TOOL = "graphrag__hybrid_search"
CANARIES = ("phase6-auth-credential-canary", "phase6-prompt-canary", "phase6-hidden-thought-canary",
            "phase6-tool-record-canary", "phase6-upstream-error-canary", "phase6-retrieved-id-canary")
AUTH, PROMPT, THOUGHT, RESULT, ERROR, RAW_ID = CANARIES
HITS = {"result": {"final_retrieval": {"other-part": ["ordinary"], RAW_ID: [RESULT]},
                   "rows": [{"value": AUTH}]}}
STARTED = Event()


def assert_clean(value):
    wire = json.dumps(value, ensure_ascii=False)
    assert not any(canary in wire for canary in CANARIES), "A synthetic diagnostic canary crossed the boundary"


def tokens():
    get_collected_usage().append({"caller_name": AUTH, "input_tokens": 7, "output_tokens": 3,
                                  "total_tokens": 10, "cost": 0.001, "provider_details": PROMPT})


def answer():
    return GraphRAGResponse(natural_language_response="Synthetic answer.", answered_question=True,
                              response_type="message", query_sources={
        **HITS, "reasoning": [f"* {RAW_ID}"], "citations": [RAW_ID], "retrieved_citations": ["other-part", RAW_ID],
        "plan": {"strategy": THOUGHT}, "agent_steps": [{"node": AUTH, "input": PROMPT, "output": RESULT}],
        "credentials": AUTH, "restricted_value": RESULT,
    })


def stream(events, repeats):
    tokens()
    yield {"entry": {"prompt": PROMPT, "password": AUTH}}
    for _ in range(repeats):
        tokens()
        yield {"supportai": {"context": HITS, "chosen_retriever": "hybridsearch", "reasoning": THOUGHT}}
    tokens()
    yield {"generate_answer": {"answer": answer()}}


def build_plan(*args, **kwargs):
    tokens()
    return Plan(strategy=THOUGHT, steps=[
        PlanStep(id="S1", tool=TOOL, args={"password": AUTH, "prompt": PROMPT}, rationale=THOUGHT),
        PlanStep(id="A", tool="", kind="answer", depends_on=["S1"]),
    ])


def run_tool(name, args, ctx):
    tokens()
    return {"ok": True, "summary": RESULT, "context": HITS, "query": PROMPT, "attempts": [ERROR]}


def synthesize(llm, question, *args, **kwargs):
    if question == "synthetic failure":
        raise RuntimeError(ERROR)
    if question == "synthetic disconnect":
        STARTED.set()
        time.sleep(1.2)
    tokens()
    return answer()


class ReactiveModel:
    agentic_agent_prompt = PROMPT

    def __init__(self):
        self.iteration = 0

    def invoke_with_tools(self, *args, **kwargs):
        tokens()
        self.iteration += 1
        if self.iteration == 1:
            return AIMessage(content=THOUGHT, tool_calls=[
                {"name": TOOL, "args": {"api_key": AUTH}, "id": "one"},
                {"name": AUTH, "args": {"password": AUTH}, "id": "two"},
            ])
        return AIMessage(content=THOUGHT)

    def parse_answer_output(self, _):
        return SimpleNamespace(generated_answer="Synthetic answer.", citation=[RAW_ID, "not-a-retrieved-source"])


def deterministic_agent(graph, conn, _cypher, mode, pattern, ws=None):
    assert graph == conn.graphname == GRAPH
    queue = Q() if ws else None
    if mode == "classic":
        agent = classic.TigerGraphAgent.__new__(classic.TigerGraphAgent)
        agent.model_name = "phase6-fixture"
        agent.q = queue
        agent.agent = SimpleNamespace(stream=lambda value: stream(value, 70 if pattern == "hybridsearch" else 1))
        return agent

    def run(question, conversation):
        start_usage_collection()
        try:
            ctx = SimpleNamespace(conn=conn, graphrag_cfg={}, emit=queue.put if queue else lambda _: None)
            if pattern == "reactive":
                return reactive.run_react(ctx, ReactiveModel(), question, conversation)
            return planned.run_agentic(ctx, object(), question, conversation)
        finally:
            reset_usage_collection()
            if queue:
                queue.put(DONE)

    return SimpleNamespace(question_for_agent=run, q=queue)


def code(response, expected=200):
    assert response.status_code == expected, (response.request.url.path, response.status_code, expected)
    return response


def query(client, question=QUESTION, mode="classic", pattern="auto", *, cid=None, key=None, status=200):
    params = {"q": question, "mode": mode, "rag_pattern": pattern, "include_fields": "all"}
    if cid:
        params["conversation_id"] = cid
    response = code(client.get(f"/ui/{GRAPH}/query", params=params,
                               headers={"Idempotency-Key": key or str(uuid4())}), status)
    return json.loads(response.json()) if status == 200 else None


def trace(client, message_id, status=200):
    response = code(client.get(f"/ui/trace/{message_id}"), status)
    if status == 200:
        assert response.headers.get("Cache-Control") == "private, no-store"
        record = response.json()
        assert record["message_id"] == message_id
        assert_clean(record)
        return record


def socket_open(client):
    return connect(f"ws://127.0.0.1:8000/ui/{GRAPH}/chat?mode=agentic&rag_pattern=planned",
                   open_timeout=10, close_timeout=3)


def handshake(socket, client):
    socket.send(client.headers["Authorization"])
    socket.send("new")
    return json.loads(socket.recv(timeout=12))["conversation_id"]


def rows(client, cid):
    return code(client.get(f"/ui/conversation/{cid}")).json()


def wait_for(check):
    for _ in range(45):
        if found := check():
            return found
        time.sleep(0.15)
    raise AssertionError("No terminal trace appeared")


def tigergraph(a, b):
    repo = app.state.history_service.repository
    transport = repo.db.transport
    send = transport.request
    wire_counts = {"mutation_batches": 0, "nonempty_journal_plans": 0}
    lose_finish = []
    witness = {}

    def inspect(method, path, payload, headers):
        if path.startswith("/restpp/graph/"):
            assert_clean(payload)
            wire_counts["mutation_batches"] += 1
            vertices = (payload or {}).get("vertices", {})
            for op in vertices.get("CH_Operation", {}).values():
                if op.get("plan_json", {}).get("value"):
                    wire_counts["nonempty_journal_plans"] += 1
            for _, room in vertices.get("CH_Conversation", {}).items():
                if (lose_finish and room.get("lifecycle_state", {}).get("value") == "ACTIVE"
                        and room.get("active_trace_id", {}).get("value") == ""):
                    result = send(method, path, payload, headers)
                    assert result[0] == 200 and result[1]["error"] is False
                    witness["answer_id"] = room["tail_message_id"]["value"]
                    raise StorageError("Probe discarded a drained FINISH publication response")
        return send(method, path, payload, headers)

    transport.request = inspect
    events = {}
    first = query(a)
    assert_clean(first)
    assert first["query_sources"] == {"reasoning": ["* Source 2"], "citations": ["Source 2"]}
    ctrace = trace(a, first["message_id"])
    assert ctrace["query_sources"]["token_usage"]["total_tokens"] == 30
    assert ctrace["query_sources"]["retrieval"]["retrieved_count"] == 2
    assert ctrace["query_sources"]["reasoning"] == ["* Source 2"]
    assert ctrace["query_sources"]["engine"] == "classic"
    events["classic"] = [event["node"] for event in ctrace["query_sources"]["agent_steps"]]
    assert events["classic"] == ["entry", "supportai", "generate_answer"]
    trace(a, first["parent_id"], 404)
    trace(b, first["message_id"], 403)
    own = query(b)
    trace(b, own["message_id"], 403)
    trace(a, own["message_id"], 404)

    with socket_open(a) as socket:
        cid = handshake(socket, a)
        socket.send(QUESTION)
        while True:
            msg = json.loads(socket.recv(timeout=30))
            assert_clean(msg)
            if msg.get("response_type") != "progress":
                break
    assert msg["conversation_id"] == cid
    ptrace = trace(a, msg["message_id"])["query_sources"]
    events["planned"] = [event["node"] for event in ptrace["agent_steps"]]
    assert events["planned"] == ["plan", "tool", "answer"]
    assert ptrace["agent_steps"][1]["output"] == {"tool": TOOL, "ok": True, "retrieved_count": 2}

    rmsg = query(a, mode="agentic", pattern="reactive")
    rtrace = trace(a, rmsg["message_id"])["query_sources"]
    events["reactive"] = [event["node"] for event in rtrace["agent_steps"]]
    assert events["reactive"] == ["react_iteration", "tool", "tool", "answer"]
    assert rtrace["token_usage"]["total_tokens"] == 40
    assert rtrace["agent_steps"][2]["output"]["tool"] == "restricted_tool"

    failed = query(a, "synthetic failure", "agentic", "planned")
    assert_clean(failed)
    incomplete = trace(a, failed["message_id"])
    assert incomplete["error"] == "agent_failed" and incomplete["query_sources"]["trace_status"] == "FAILED"
    assert [s["node"] for s in incomplete["query_sources"]["agent_steps"]] == ["plan", "tool"]

    with socket_open(a) as socket:
        cid = handshake(socket, a)
        socket.send("synthetic disconnect")
        assert STARTED.wait(15)
    user = rows(a, cid)[0]["message_id"]

    def cancelled():
        response = a.get(f"/ui/trace/{user}")
        if response.status_code == 404:
            return None
        return code(response).json()

    cancel = wait_for(cancelled)
    assert_clean(cancel)
    assert len(rows(a, cid)) == 1
    assert not cancel["natural_language_response"] and cancel["error"] == "caller_disconnected"
    assert cancel["query_sources"]["trace_status"] == "CANCELLED"
    assert cancel["query_sources"]["kept_steps"] >= 2

    capped = query(a, pattern="hybridsearch")
    limited = trace(a, capped["message_id"])["query_sources"]
    assert limited["is_truncated"] and limited["kept_steps"] == 64 and limited["omitted_steps"] == 8
    assert limited["token_usage"]["total_tokens"] == 720

    with repo.access():
        view = repo.db.snapshot({"CH_Message": [first["message_id"], capped["message_id"]]})
        first_id = view.row("CH_Message", first["message_id"])["turn_key"]
        last_id = view.row("CH_Message", capped["message_id"])["turn_key"]
        step_ids = [f"{last_id}/{order}" for order in range(1, 65)]
        snapshot = repo.db.snapshot({"CH_Trace": [first_id, last_id], "CH_TraceStep": step_ids})
        assert snapshot.row("CH_Trace", last_id)["total_tokens"] == 720
        assert [snapshot.row("CH_TraceStep", ident)["step_no"] for ident in step_ids] == list(range(1, 65))
        assert_clean(snapshot.rows)
        repo.db.vertices({"CH_Trace": {first_id: {"expires_ms": clock_ms() - 60000}}})
    trace(a, first["message_id"], 404)
    code(a.delete(f"/ui/conversation/{rmsg['conversation_id']}"))
    trace(a, rmsg["message_id"], 404)

    orphan_key = str(uuid4())
    orphan = asyncio.run(app.state.history_service.open_chat_turn(
        a.headers["Authorization"], GRAPH, orphan_key, None, QUESTION,
        engine="classic:auto", model=ui.get_chat_config(GRAPH).get("llm_model", "unknown")))
    trace(a, orphan.question_id, 404)
    lose_finish.append(True)
    query(a, status=503)
    assert len(repo.db.pending()) == 1 and witness["answer_id"]
    assert not list(Path(ui.TRACE_LOGS_DIR).glob("*.json"))
    return {"engines": events, **wire_counts, "legacy_trace_json_files": 0, "expired_trace_http_status": 404,
            "truncated": {"kept": 64, "omitted": 8}, "no_canaries_in_mutations_or_trace": True,
            "verified": ["owner plus superuser", "readable answerless cancellation", "failed trace",
                         "readback and ordered slash IDs", "expired and deleted trace denial", "safe progress and citations"],
            "receipt": {"answer_id": witness["answer_id"], "interrupted_question": orphan.question_id,
                        "interrupted_conversation": orphan.conversation_id, "interrupted_key": orphan_key}}


def restart(a, b):
    receipt = json.loads((PRIVATE / "receipt.json").read_text())
    recovered = trace(a, receipt["answer_id"])
    assert [s["node"] for s in recovered["query_sources"]["agent_steps"]] == ["entry", "supportai", "generate_answer"]
    assert app.state.history_service.repository.db.pending() == []
    trace(b, receipt["answer_id"], 403)
    query(a, cid=receipt["interrupted_conversation"], key=receipt["interrupted_key"], status=409)
    interrupted = trace(a, receipt["interrupted_question"])
    assert interrupted["error"] == "interrupted" and not interrupted["natural_language_response"]
    assert interrupted["query_sources"]["trace_status"] == "CANCELLED"
    assert not list(Path(ui.TRACE_LOGS_DIR).glob("*.json"))
    return {"recovered_finish_steps": 3, "interrupted_trace_via_question_id": True, "legacy_trace_json_files": 0}


def legacy(a, _):
    assert app.state.history_service is None
    msg = query(a)
    response = code(a.get(f"/ui/trace/{msg['message_id']}")).json()
    assert response["query_sources"]["agent_steps"] and list(Path(ui.TRACE_LOGS_DIR).glob("*.json"))
    assert len(rows(a, msg["conversation_id"])) == 2
    return {"legacy_trace_endpoint": True, "legacy_trace_json_files": 1, "sqlite_messages": 2}


def live(a, _):
    # Avoid bootstrapping a vector index for the synthetic no-retrieval triage.
    classic.get_embedding_store = lambda graph=GRAPH: SimpleNamespace(conn=SimpleNamespace(graphname=graph))
    result = query(a, "For a smoke test, please greet me briefly. No data lookup is needed.", "agentic", "planned")
    data = trace(a, result["message_id"])
    diagnostics = data["query_sources"]
    usage = diagnostics.get("token_usage", {}).get("total_tokens", 0)
    return {"attempted": True, "status": diagnostics["trace_status"], "engine": diagnostics.get("engine"),
            "observed_tokens": usage, "live_model_answer_verified": diagnostics["trace_status"] == "SUCCEEDED"
            and diagnostics.get("engine") == "triage" and usage > 0}


def main():
    scenario = sys.argv[1]
    if scenario != "live":
        ui._chat_agent = deterministic_agent
        planned.plan_question = build_plan
        planned.schema_summary = lambda _: PROMPT
        planned.synthesize = synthesize
        tool_registry.run = run_tool
        tool_registry.lc_tools_spec = lambda _: []
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=8000, ws="websockets-sansio",
                                          log_level="warning", access_log=False))
    worker = Thread(target=server.run, daemon=True)
    worker.start()
    try:
        end = time.monotonic() + 45
        while not server.started and worker.is_alive() and time.monotonic() < end:
            time.sleep(0.1)
        assert server.started
        accounts = json.loads((PRIVATE / "test-users.json").read_text())

        def client(name):
            value = base64.b64encode(f"{name}:{accounts[name]}".encode()).decode()
            return httpx.Client(base_url=URL, timeout=60, headers={"Authorization": "Basic " + value})

        with client(ADMIN) as a, client(READER) as b:
            assert code(a.post("/ui/ui-login")).json()["username"] == ADMIN
            if scenario == "tigergraph":
                assert code(b.post("/ui/ui-login")).json()["username"] == READER
            result = {"tigergraph": tigergraph, "restart": restart, "legacy": legacy, "live": live}[scenario](a, b)
        print("PHASE5_RESULT", json.dumps(result), flush=True)
    finally:
        server.should_exit = True
        worker.join(timeout=25)
        assert not worker.is_alive()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc(file=sys.__stderr__)
        raise SystemExit(1) from None
