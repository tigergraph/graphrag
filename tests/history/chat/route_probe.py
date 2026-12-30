"""Exercise the built backend over real localhost HTTP and WebSocket transports."""

import asyncio
import base64
import json
import os
import sys
import time
import traceback
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Thread
from uuid import UUID, uuid4

import certifi
import httpx
import uvicorn
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

PRIVATE = Path("/run/phase5-private")
bundle = Path("/tmp/phase5-ca.pem")
bundle.write_bytes(Path(certifi.where()).read_bytes() + b"\n" + (PRIVATE / "ca.pem").read_bytes())
os.environ["REQUESTS_CA_BUNDLE"] = str(bundle)

from common.py_schemas.schemas import GraphRAGResponse
from history import StorageError
from main import app
from routers import ui

GRAPH = "ChStageProbe"
ROOT = "http://127.0.0.1:8000"
USERS = ("phase4_reader_a", "phase4_reader_b")
DIAGNOSTIC = "phase5-private-diagnostic-witness"
started = Event()
calls = []


def example_agent(graph, conn, *_args, **_kwargs):
    assert graph == conn.graphname == GRAPH


async def answer(_agent, question, history, _graph, socket, **_kwargs):
    calls.append(question)
    if question.startswith("wait:"):
        started.set()
        await asyncio.sleep(1.5)
    else:
        await asyncio.sleep(0)
    if socket:
        await socket.send_json({"response_type": "progress", "content": "Thinking"})
    reply = question
    if question == "recall":
        reply = next((pair["query"] for pair in reversed(history) if pair["query"].startswith("remember:")), "missing")
    result = GraphRAGResponse(natural_language_response=reply, answered_question=True, response_type="message",
                              query_sources={"agent_steps": [{"output": DIAGNOSTIC}],
                                             "result": {"rows": [{"example": "public", "trace": DIAGNOSTIC}]}})
    if question == "fail":
        result._error = DIAGNOSTIC
    return result


def uuid():
    return str(uuid4())


def auth_for(name, password):
    return "Basic " + base64.b64encode(f"{name}:{password}".encode()).decode()


def assert_code(response, status=200):
    assert response.status_code == status, (response.request.method, response.request.url.path, response.status_code)
    return response


def query(client, question, cid=None, request_id=None, *, graph=GRAPH, status=200):
    params = {"q": question, "include_fields": "all"}
    if cid:
        params["conversation_id"] = cid
    response = assert_code(client.get(f"/ui/{graph}/query", params=params,
                                    headers={"Idempotency-Key": request_id or uuid()}), status)
    return json.loads(response.json()) if status == 200 else None


def received(socket):
    while True:
        message = json.loads(socket.recv(timeout=35))
        if message.get("response_type") != "progress" and "notice" not in message:
            return message


@contextmanager
def chat(client, cid="new", *, requested=None, graph=GRAPH):
    url = f"ws://127.0.0.1:8000/ui/{graph}/chat"
    if requested:
        url += "?request_ids=true&first_request_id=" + requested
    with connect(url, open_timeout=15, close_timeout=4) as socket:
        socket.send(client.headers["Authorization"])
        socket.send(cid)
        yield socket


def assert_sanitized(message):
    assert DIAGNOSTIC not in json.dumps(message)
    assert message["query_sources"] == {"result": {"rows": [{"example": "public"}]}}


def conversation(client, cid, status=200, **params):
    return assert_code(client.get(f"/ui/conversation/{cid}", params=params), status)


def wait_for(check):
    for _ in range(40):
        value = check()
        if value:
            return value
        time.sleep(0.15)
    raise AssertionError("Timed out waiting for persisted state")


def snapshot(cid, message_id=None):
    service = app.state.history_service
    with service.repository.access():
        db = service.repository.db
        ids = {"CH_Conversation": [cid]}
        if message_id:
            ids["CH_Message"] = [message_id]
        view = db.snapshot(ids)
        room = view.row("CH_Conversation", cid)
        if message_id:
            trace_id = view.row("CH_Message", message_id)["turn_key"]
        else:
            trace_id = room["active_trace_id"]
        trace = db.snapshot({"CH_Trace": [trace_id]}).row("CH_Trace", trace_id) if trace_id else None
        return room, trace


def tigergraph(a, b):
    assert app.state.history_backend == "tigergraph"
    assert_code(a.post("/ui/ui-login", headers={"Authorization": "Basic invalid"}), 401)
    first_id = uuid()
    with chat(a, requested=first_id) as socket:
        cid = received(socket)["conversation_id"]
        assert UUID(cid)
        conversation(a, cid, 404)
        socket.send(json.dumps({"message": "remember: phase5-alpha", "request_id": first_id}))
        first = received(socket)
        assert first["conversation_id"] == cid
        assert_sanitized(first)
        socket.send(json.dumps({"message": "recall", "request_id": uuid()}))
        second = received(socket)
        assert second["content"] == "remember: phase5-alpha"
    path = f"/ui/conversation/{cid}"
    first_again = query(a, "remember: phase5-alpha", cid, first_id)
    assert first_again == first
    query(a, "changed retry", cid, first_id, status=409)
    assert calls.count("remember: phase5-alpha") == 1 and "changed retry" not in calls

    messages = conversation(a, cid).json()
    assert [m["role"] for m in messages] == ["user", "system"] * 2
    assert all(right["parent_id"] == left["message_id"] for left, right in zip(messages, messages[1:]))
    assert all(DIAGNOSTIC not in json.dumps(m) for m in messages)
    page = conversation(a, cid, limit=2)
    cursor = page.headers["X-History-Next-Cursor"]
    assert page.json() == messages[-2:]
    assert conversation(a, cid, limit=2, cursor=cursor).json() == messages[:2]
    conversation(a, cid, 400, limit=2, cursor=cursor + "tampered")
    assert_code(a.get(f"/ui/user/{USERS[0]}")).json()[0]["conversation_id"] == cid

    other = query(b, "remember: phase5-beta")
    assert other["conversation_id"] != cid
    assert query(b, "recall", other["conversation_id"])["content"] == "remember: phase5-beta"
    count = len(calls)
    conversation(b, cid, 404)
    assert_code(b.get(f"/ui/user/{USERS[0]}"), 404)
    query(b, "cross-user append", cid, status=404)
    query(a, "wrong graph append", cid, graph="ChWriteProbe", status=404)
    query(a, "missing conversation append", uuid(), status=404)
    with chat(b, cid) as rejected:
        try:
            received(rejected)
        except ConnectionClosed as exc:
            assert exc.rcvd.code == 1008
        else:
            raise AssertionError("Cross-user WebSocket admitted")
    assert len(calls) == count

    feedback = {"conversation_id": cid, "message_id": second["message_id"], "feedback": 1, "comment": "synthetic"}
    assert_code(b.post("/ui/feedback", json=feedback), 404)
    assert_code(b.delete(path), 404)
    assert_code(a.post("/ui/feedback", json={**feedback, "message_id": first["parent_id"]}), 404)
    feedback_id = uuid()
    for _ in range(2):
        assert_code(a.post("/ui/feedback", json=feedback, headers={"Idempotency-Key": feedback_id}))
    assert conversation(a, cid).json()[-1]["feedback"] == 1
    assert any(row["message_id"] == second["message_id"] for row in assert_code(a.get("/ui/get_feedback")).json())
    assert_code(a.get(f"/ui/trace/{second['message_id']}"), 404)
    _, trace = snapshot(cid, second["message_id"])
    assert trace["trace_state"] == "SUCCEEDED" and trace["metadata_json"] == "{}" and not trace["kept_steps"]

    failed = query(a, "fail", cid)
    assert failed["response_type"] == "error" and DIAGNOSTIC not in json.dumps(failed)
    _, trace = snapshot(cid, failed["message_id"])
    assert trace["trace_state"] == "FAILED" and trace["error_code"] == "agent_failed"
    assert query(a, "recall", cid)["content"] == "remember: phase5-alpha"

    started.clear()
    with chat(a, cid) as socket:
        assert received(socket)["conversation_id"] == cid
        socket.send("wait: disconnect")
        assert started.wait(15)
        pending_room, pending_trace = snapshot(cid)
        assert pending_trace["trace_state"] == "RUNNING"
        query(a, "conflicting turn", cid, status=409)
    wait_for(lambda: not snapshot(cid)[0]["active_trace_id"])
    _, trace = snapshot(cid, pending_room["tail_message_id"])
    assert trace["trace_state"] == "CANCELLED" and trace["error_code"] == "caller_disconnected"
    assert query(a, "recall", cid)["content"] == "remember: phase5-alpha"

    started.clear()
    other_cid = other["conversation_id"]
    with chat(b, other_cid) as socket:
        assert received(socket)["conversation_id"] == other_cid
        socket.send("wait: deletion")
        assert started.wait(15)
        delete_id = uuid()
        for _ in range(2):
            assert_code(b.delete(f"/ui/conversation/{other_cid}", headers={"Idempotency-Key": delete_id}))
        try:
            received(socket)
        except ConnectionClosed as exc:
            assert exc.rcvd.code == 1008
        else:
            raise AssertionError("Late completion returned an answer after deletion")
    conversation(b, other_cid, 404)
    query(b, "append after deletion", other_cid, status=404)
    deleted = snapshot(other_cid)[0]
    assert deleted["lifecycle_state"] == "DELETED"
    _, trace = snapshot(other_cid, deleted["tail_message_id"])
    assert trace["trace_state"] == "CANCELLED" and trace["error_code"] == "conversation_deleted"

    records = conversation(a, cid).json()
    assert not list(Path(ui.TRACE_LOGS_DIR).glob("*.json"))
    # Drop a successful publication response at the transport boundary.
    # The intercepted request is fully drained before we ask for restart.
    transport = app.state.history_service.repository.db.transport
    original_request = transport.request
    dropped = []

    def lose_publish(method, path, body, headers):
        status, result = original_request(method, path, body, headers)
        rooms = (body or {}).get("vertices", {}).get("CH_Conversation", {})
        if any(row.get("lifecycle_state", {}).get("value") == "ACTIVE" for row in rooms.values()):
            assert status == 200 and result["error"] is False
            dropped.append(True)
            raise StorageError("Synthetic lost publication response after drained request")
        return status, result

    orphan_request = uuid()
    transport.request = lose_publish
    try:
        query(a, "synthetic interrupted turn", cid, orphan_request, status=503)
    finally:
        transport.request = original_request
    assert dropped == [True]
    assert len(app.state.history_service.repository.db.pending()) == 1
    conversation(a, cid, 503)
    assert "synthetic interrupted turn" not in calls
    return {"checks": ["two owners", "HTTP and WebSocket persistence and recall", "stable first-turn replay",
                       "conflicting replay", "pagination and cursor tampering", "cross-user and graph denial",
                       "feedback read/write and replay", "trace route disabled and metadata minimized",
                       "failed and cancelled trace lifecycle", "active-turn conflict", "deletion and late finish denial",
                       "drained lost publication response returned 503 and blocked subsequent reads"],
            "receipt": {"conversation_id": cid, "message_ids": [row["message_id"] for row in records],
                        "interrupted_request_id": orphan_request},
            "persisted_message_count": len(records)}


def restart(a, b):
    receipt = json.loads((PRIVATE / "receipt.json").read_text())
    cid = receipt["conversation_id"]
    messages = conversation(a, cid).json()
    assert [row["message_id"] for row in messages[:-1]] == receipt["message_ids"]
    assert messages[-1]["role"] == "user" and messages[-1]["content"] == "synthetic interrupted turn"
    assert app.state.history_service.repository.db.pending() == []
    conversation(b, cid, 404)
    query(a, "synthetic interrupted turn", cid, receipt["interrupted_request_id"], status=409)
    _, trace = snapshot(cid, messages[-1]["message_id"])
    assert trace["trace_state"] == "CANCELLED" and trace["error_code"] == "interrupted"
    assert query(a, "recall", cid)["content"] == "remember: phase5-alpha"
    assert "synthetic interrupted turn" not in calls
    return {"same_message_ids": True, "ownership_still_enforced": True, "context_recall": True,
            "pending_publication_recovered": True, "interrupted_turn_cancelled_without_agent_replay": True}


def legacy(a, _b):
    assert app.state.history_backend == "legacy" and app.state.history_service is None
    with chat(a) as socket:
        cid = received(socket)["conversation_id"]
        socket.send("remember: phase5-legacy")
        first = received(socket)
        assert first["conversation_id"] == cid and "agent_steps" in first["query_sources"]
        socket.send("recall")
        assert received(socket)["content"] == "remember: phase5-legacy"
    assert query(a, "recall", cid)["content"] == "remember: phase5-legacy"
    assert len(conversation(a, cid).json()) == 6
    assert list(Path(ui.TRACE_LOGS_DIR).glob("*.json"))
    return {"websocket_and_http": True, "sqlite_history": True, "trace_files": True}


def main():
    scenario = sys.argv[1]
    ui._chat_agent = example_agent
    ui.run_agent = answer
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=8000, ws="websockets-sansio",
                                          log_level="warning", access_log=False))
    worker = Thread(target=server.run, daemon=True)
    worker.start()
    try:
        deadline = time.monotonic() + 45
        while not server.started and worker.is_alive() and time.monotonic() < deadline:
            time.sleep(0.1)
        assert server.started, "Application did not start"
        accounts = json.loads((PRIVATE / "test-users.json").read_text())
        owner = "tigergraph" if scenario == "legacy" else USERS[0]
        with (httpx.Client(base_url=ROOT, headers={"Authorization": auth_for(owner, accounts[owner])},
                           timeout=35) as a,
              httpx.Client(base_url=ROOT, headers={"Authorization": auth_for(USERS[1], accounts[USERS[1]])},
                           timeout=35) as b):
            logins = ((a, owner),) if scenario == "legacy" else tuple(zip((a, b), USERS))
            for client, user in logins:
                login = assert_code(client.post("/ui/ui-login")).json()
                assert login["username"] == user and GRAPH in login["graphs"]
                assert assert_code(client.get("/ui/list_graphs")).json()["graphs"] == login["graphs"]
            outcome = {"tigergraph": tigergraph, "restart": restart, "legacy": legacy}[scenario](a, b)
        print("PHASE5_RESULT", json.dumps(outcome), flush=True)
    finally:
        server.should_exit = True
        worker.join(timeout=20)
        assert not worker.is_alive(), "Application did not shut down"


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc(file=sys.__stderr__)
        raise SystemExit(1) from None
