"""Real HTTP/WS, service, auth and storage. Only model inference is deterministic."""
import json
import os
import runpy
import sys
import time
import traceback
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Thread
from types import SimpleNamespace

import httpx
import uvicorn
from websockets.exceptions import ConnectionClosed

PRIVATE = Path("/run/phase5-private")
p = SimpleNamespace(**runpy.run_path(str(PRIVATE / "phase5_probe.py")))
app, ui, GRAPH, uuid = p.app, p.ui, p.GRAPH, p.uuid
A, B = p.USERS
OTHER = "ChWriteProbe"
NEXT = "x-history-next-cursor"
check = p.assert_code


async def observed_answer(*args, **kwargs):
    from history.diagnostics import observe
    observe("entry", 0.001)
    return await p.answer(*args, **kwargs)


def checked_close(ws):
    try:
        p.received(ws)
    except ConnectionClosed as err:
        assert err.rcvd.code == 1008
        return
    raise AssertionError("Expected authorization close")


def trace(client, mid, status=200):
    response = check(client.get("/ui/trace/" + mid), status)
    assert response.headers["cache-control"] == "private, no-store"
    return response.json()


def cancelled(client, cid):
    p.started.clear()
    with p.chat(client, cid) as ws:
        assert p.received(ws)["conversation_id"] == cid
        ws.send("wait: cancellation")
        assert p.started.wait(15)
    p.wait_for(lambda: not p.snapshot(cid)[0]["active_trace_id"])
    message = p.conversation(client, cid).json()[-1]
    assert message["role"] == "user"
    return message["message_id"]


@contextmanager
def mapping(change):
    registry = app.state.history_service.identity.registry
    old = registry.path
    data = json.loads(old.read_text())
    change(data)
    path = Path("/tmp/phase7-registry.json")
    path.write_text(json.dumps(data))
    registry.path = path
    try:
        yield
    finally:
        registry.path = old


def assert_no_writes(repo, captured):
    with repo.access():
        assert repo.db.pending() == []
        return repo.db.snapshot(captured, links=True)


def exercise(a, b, admin, root, admin_name, users):
    history = app.state.history_service
    repo = history.repository
    authority = history.identity
    labels = {}
    for client, name in ((a, A), (b, B), (admin, admin_name), (root, "tigergraph")):
        login = check(client.post("/ui/ui-login")).json()
        assert login["username"] == name and GRAPH in login["graphs"]
        assert "ChatHistory" not in login["graphs"]
        assert check(client.get("/ui/list_graphs")).json()["graphs"] == login["graphs"]
        roles = check(client.get("/ui/roles")).json()
        assert roles["graph_roles"] == login["graph_roles"] and roles["roles"] == login["roles"]
        if client is root:
            assert "superuser" in roles["roles"] and OTHER in login["graphs"]
        else:
            role = "admin" if client is admin else "observer"
            assert role in roles["graph_roles"][GRAPH] and "superuser" not in roles["roles"]
    labels["authenticated_roles"] = ["observer A", "observer B", "knowledge graph admin", "global superuser"]

    # Track every ID touched, including the compacted operation journal.
    written, captured = [], {}
    original = repo.db.transport.request

    def record(method, path, body, headers):
        if path.startswith("/restpp/graph/"):
            written.append(True)
            for kind, rows in body.get("vertices", {}).items():
                captured.setdefault(kind, set()).update(rows)
        return original(method, path, body, headers)

    repo.db.transport.request = record
    key = uuid()
    first = p.query(a, "remember: synthetic A", request_id=key)
    cid, mid = first["conversation_id"], first["message_id"]
    other = p.query(b, "remember: synthetic B", request_id=key)
    bid = other["conversation_id"]
    assert bid != cid
    second = p.query(a, "recall", cid)
    assert second["content"] == first["content"]
    extra = p.query(a, "different room")["conversation_id"]
    mine = p.query(admin, "admin fixture")
    privileged = p.query(root, "root fixture")
    rid = privileged["conversation_id"]
    root_answer = privileged["message_id"]
    own_trace = trace(root, root_answer)
    assert own_trace["username"] == "tigergraph"
    assert [step["node"] for step in own_trace["query_sources"]["agent_steps"]] == ["entry"]
    assert "agent_steps" not in json.dumps(privileged)
    assert "agent_steps" not in p.conversation(root, rid).text
    answerless = cancelled(root, rid)
    denied_question = cancelled(a, cid)
    interrupted = trace(root, answerless)["query_sources"]
    assert interrupted["trace_status"] == "CANCELLED" and interrupted["agent_steps"][0]["node"] == "entry"
    payload = dict(conversation_id=cid, message_id=mid, feedback=1, comment="synthetic")
    vote_key = {"Idempotency-Key": uuid()}
    check(a.post("/ui/feedback", json=payload, headers=vote_key))
    assert p.conversation(a, cid).json()[1]["feedback"] == 1
    labels["owner_checks"] = ["HTTP create and recall", "shared request key scoped to two owners",
                              "feedback readback", "superuser own answered and answerless trace"]
    before = assert_no_writes(repo, captured)
    assert len(before.rows["CH_TraceStep"]) == 8
    calls, mutations = len(p.calls), len(written)
    path = "/ui/conversation/" + cid
    fake = {"username": A, "user_id": A, "principal_key": before.row("CH_Conversation", cid)["owner_key"],
            "graph_key": before.row("CH_Conversation", cid)["graph_key"], "role": "superuser"}
    for foreign in (b, admin, root):
        check(foreign.get("/ui/user/" + A, params=fake), 404)
        check(foreign.get(path, params=fake, headers={"X-Forwarded-User": A}), 404)
        p.query(foreign, first["content"], cid, key, status=404)
        check(foreign.post("/ui/feedback", json={**payload, **fake}, headers=vote_key), 404)
        check(foreign.delete(path, params=fake), 404)
        assert cid not in check(foreign.get("/ui/get_feedback", params=fake)).text
        with p.chat(foreign, cid) as ws:
            checked_close(ws)
    labels["foreign_owner"] = {"user_list": 404, "messages": 404, "chat": 404,
                               "feedback": 404, "delete": 404, "websocket": 1008,
                               "feedback_report_excludes_foreign": True}
    trace(root, mid, 404)
    trace(root, denied_question, 404)
    trace(root, privileged["parent_id"], 404)
    trace(a, mid, 403)
    trace(a, denied_question, 403)
    trace(admin, mine["message_id"], 403)
    check(a.get("/ui/trace/" + mid, params={"trace_allowed": "true", **fake}), 403)
    labels["trace_denials"] = {"owner_observer": 403, "owner_graph_admin": 403,
                               "foreign_superuser_answer_and_question": 404, "answered_question_id": 404}
    check(a.post("/ui/feedback", json={**payload, "message_id": other["message_id"]}), 404)
    check(a.post("/ui/feedback", json={**payload, "message_id": first["parent_id"]}), 404)
    check(a.post("/ui/feedback", json=payload, headers=vote_key))
    check(a.post("/ui/feedback", json={**payload, "comment": "conflict"}, headers=vote_key), 409)
    assert p.query(a, first["content"], cid, key) == first
    p.query(a, "changed", cid, key, status=409)
    p.query(root, "different graph", rid, graph=OTHER, status=404)
    with p.chat(root, rid, graph=OTHER) as ws:
        checked_close(ws)
    with p.chat(a, cid, requested=uuid()) as ws:
        assert p.received(ws)["conversation_id"] == cid
        ws.send(json.dumps({"message": first["content"], "request_id": key, **fake}))
        assert p.received(ws)["message_id"] == mid
        ws.send(json.dumps({"message": "conflict", "request_id": key}))
        assert p.received(ws)["response_type"] == "error"
    labels["replay_and_binding"] = {"unchanged_http_ws_replay": True, "changed_payload": 409,
                                     "foreign_message_feedback": 404, "user_message_feedback": 404,
                                     "wrong_authorized_graph_http": 404, "wrong_authorized_graph_ws": 1008}
    cursor = p.conversation(a, cid, limit=1).headers[NEXT]
    assert p.conversation(a, cid, limit=1, cursor=cursor).json()[0]["message_id"] == second["message_id"]
    page = check(a.get("/ui/user/" + A, params={"limit": 1})).headers[NEXT]
    check(a.get("/ui/user/" + A, params={"limit": 1, "cursor": page}))
    check(b.get("/ui/user/" + B, params={"limit": 1, "cursor": page}), 400)
    for token in ("", "A" + cursor[1:] if cursor[0] != "A" else "B" + cursor[1:], page, cursor + "="):
        p.conversation(a, cid, 400, limit=1, cursor=token)
    p.conversation(a, extra, 400, limit=1, cursor=cursor)
    p.conversation(b, bid, 400, limit=1, cursor=cursor)
    labels["cursor"] = {"valid_pages": 200, "tampered_empty_cross_owner_room_and_type": 400}

    auth = a.headers["authorization"]
    check(a.get(path, headers=[("Authorization", auth), ("Authorization", b.headers["authorization"])]), 401)
    check(a.get(path, headers={"Sec-Fetch-Site": "cross-site"}), 403)
    check(a.get(path, headers={"Authorization": p.auth_for(A, users[B])}), 401)
    check(a.get(path, headers={"Authorization": "Bearer invalid-phase7"}), 401)
    check(a.get(path, headers={"Authorization": p.auth_for("__GSQL__secret", users["fixture_secret"])}))
    assert "no-store" in check(a.get(path)).headers["cache-control"]
    metrics = check(a.get("/metrics")).text
    assert all(ident not in metrics for ident in (A, cid, mid, answerless))
    labels["identity"] = {"ambiguous_header": 401, "wrong_password": 401, "bad_token": 401,
                          "secret_owner": 200, "cross_site": 403, "metrics_without_fixture_ids": True}
    config = check(root.get("/ui/config")).text
    assert all(item not in config for item in (
        "HISTORY_", os.environ["HISTORY_TIGERGRAPH_URL"], (PRIVATE / "bearer").read_text(),
        (PRIVATE / "digest").read_text(), fake["principal_key"], fake["graph_key"]))
    labels["private_config_absent"] = True
    for uri in ("ChatHistory/query", "ChatHistory/query_with_history", "ChatHistory/generate_cypher",
                "chathistory/supportai/search", "ChatHistory/graphrag/initialize",
                "ui/ChatHistory/create_graph", "ui/ChatHistory/initialize_graph",
                "ui/ChatHistory/migration/apply", "ui/ChatHistory/create_ingest"):
        check(root.post("/" + uri, json={}), 404)
    for uri in ("ChatHistory/list_registered_queries", "ui/ChatHistory/query",
                "ui/ChatHistory/check_init_eligibility", "ui/ChatHistory/mcp_servers",
                "ui/image_vertex/ChatHistory/image", "ui/config?graphname=ChatHistory",
                "ui/prompts?graphname=ChatHistory"):
        check(root.get("/" + uri), 404)
    for uri in ("db", "db/test", "llm", "llm/test"):
        check(root.post("/ui/config/" + uri, json={}), 403)
    check(root.post("/ui/mcp_servers/test", json={}), 403)
    check(root.post("/ui/config/graphrag", json={"ecc": "https://example.invalid"}), 403)
    for uri in ("config/graphrag", "prompts"):
        check(root.post("/ui/" + uri, json={"graphname": "ChatHistory"}), 404)
    with p.chat(root, graph="ChatHistory") as ws:
        checked_close(ws)
    check(root.post("/ui/config/graphrag", json={"scope": "graph", "graphname": "invalid/name"}), 404)
    labels["private_graph"] = {"reserved_graph_http": 404, "reserved_graph_ws": 1008, "target_overrides": 403}

    def retire(data):
        data["accounts"][0]["active"] = False

    def replace(data):
        data["accounts"][0].update(principal_key=uuid(), generation_id=uuid())

    def rotate(data):
        data["graphs"][0]["incarnation_id"] = uuid()

    with p.chat(a, cid) as ws:
        assert p.received(ws)["conversation_id"] == cid
        with mapping(retire):
            check(a.get(path), 401)
            check(a.delete(path), 401)
            check(a.post("/ui/feedback", json=payload), 401)
            ws.send("retired account")
            checked_close(ws)
    for change in (replace, rotate):
        with p.chat(a) as ws:
            assert p.received(ws)["conversation_id"]
            with mapping(change):
                check(a.get(path), 404)
                assert check(a.get("/ui/user/" + A)).json() == []
                ws.send("mapping changed")
                checked_close(ws)
    with mapping(lambda d: d["graphs"][0].update(active=False)):
        check(a.delete(path), 404)
        check(a.get(path), 404)
        trace(root, answerless, 404)
        assert GRAPH not in check(root.get("/ui/list_graphs")).json()["graphs"]
    with mapping(lambda d: d["accounts"][0].update(generation_id=uuid())):
        check(a.get(path), 503)
    labels["enrollment"] = {"retired_account": 401, "retired_graph": 404, "replacement_account_or_graph": 404,
                            "stale_socket": 1008, "reused_principal_different_generation": 503}
    minted = authority._json(authority._send("POST", "/gsql/v1/tokens",
                             headers={"Authorization": auth}, json={"lifetime": 5}))
    with httpx.Client(base_url=p.ROOT, headers={"Authorization": "Bearer " + minted["token"]}, timeout=35) as bearer:
        check(bearer.get(path))
        with p.chat(bearer, cid) as ws:
            assert p.received(ws)["conversation_id"] == cid
            time.sleep(6)
            check(bearer.get(path), 401)
            check(bearer.delete(path), 401)
            ws.send("expired credential")
            checked_close(ws)
    labels["expired_bearer"] = {"initial": 200, "after_expiry": 401, "socket_after_expiry": 1008}
    # Open a second socket before revocation. The old Basic credential
    # must also fail after the one-use validation account is removed.
    with p.chat(admin, own := mine["conversation_id"]) as pending:
        assert p.received(pending)["conversation_id"] == own
        revoke_graph(admin, root, admin_name, authority, own)
        authority._send("POST", "/gsql/v1/statements",
                        headers={"Authorization": root.headers["authorization"], "Content-Type": "text/plain"},
                        content=f"DROP USER {admin_name}".encode())
        check(admin.post("/ui/ui-login"), 401)
        check(admin.delete("/ui/conversation/" + own), 401)
        pending.send("removed account")
        checked_close(pending)
    labels["revoked_grant"] = {"read_delete": 404, "open_socket": 1008}
    labels["revoked_basic"] = {"login_delete": 401, "open_socket": 1008}
    assert len(p.calls) == calls and len(written) == mutations
    assert before == assert_no_writes(repo, captured)
    labels["denial_and_replay_window"] = {"additional_writes": len(written) - mutations,
                                            "additional_agent_calls": len(p.calls) - calls,
                                            "unchanged_vertices": {k: len(v) for k, v in before.rows.items()},
                                            "unchanged_links": len(before.links), "pending": 0}
    delete_key = {"Idempotency-Key": uuid()}
    for _ in range(2):
        check(a.delete(path, headers=delete_key))
    after_delete = assert_no_writes(repo, captured)
    p.query(a, first["content"], request_id=key, status=404)
    p.query(a, first["content"], cid, key, status=404)
    check(a.post("/ui/feedback", json=payload, headers=vote_key), 404)
    check(a.get(path), 404)
    assert after_delete == assert_no_writes(repo, captured)
    labels["delete"] = {"owner_and_replay": 200, "deleted_read_turn_and_feedback_replay": 404}
    assert not list(Path(ui.TRACE_LOGS_DIR).glob("*.json"))
    labels["receipt"] = {"root_answer": root_answer, "root_question": answerless,
                         "deleted": cid, "other": bid, "active": extra}
    return labels


def revoke_graph(admin, root, admin_name, authority, own):
    # Revoke only the validation account's temporary graph grant.
    with p.chat(admin, own) as ws:
        assert p.received(ws)["conversation_id"] == own
        assert admin_name.startswith("phase7_") and admin_name.isidentifier()
        authority._send("POST", "/gsql/v1/statements",
                        headers={"Authorization": root.headers["authorization"], "Content-Type": "text/plain"},
                        content=f"REVOKE ROLE admin ON GRAPH {GRAPH} FROM {admin_name}".encode())
        check(admin.get("/ui/conversation/" + own), 404)
        check(admin.delete("/ui/conversation/" + own), 404)
        ws.send("revoked graph role")
        checked_close(ws)


def restart(a, b, root):
    receipt = json.loads((PRIVATE / "receipt.json").read_text())
    p.conversation(a, receipt["active"])
    p.conversation(a, receipt["deleted"], 404)
    p.conversation(b, receipt["active"], 404)
    p.conversation(root, receipt["other"], 404)
    assert trace(root, receipt["root_answer"])["query_sources"]["agent_steps"][0]["node"] == "entry"
    trace(root, receipt["root_question"])
    trace(a, receipt["root_question"], 403)
    return dict(owner_read=True, deleted_hidden=True, foreign_denied=True,
                protected_trace_and_answerless=True)


def legacy(root, b):
    result = p.legacy(root, b)
    base = ui.graphrag_config["chat_history_api"]
    assert base.startswith("http://tg-phase7-sqlite-")
    # Seed a second owner's row in the throwaway Go database. The original
    # sidecar accepts only a proxy-supplied Basic username for this write.
    foreign = dict(conversation_id=uuid(), message_id=uuid(), content="foreign fixture", role="system")
    check(httpx.post(base + "/conversation", headers={"Authorization": b.headers["Authorization"]}, json=foreign))
    report = check(root.get("/ui/get_feedback")).json()
    assert len(report) == 6 and foreign["conversation_id"] not in json.dumps(report)
    own = next(row for row in report if row["role"] == "system")
    vote = dict(conversation_id=own["conversation_id"], message_id=own["message_id"], feedback=1)
    check(root.post("/ui/feedback", json=vote))
    check(root.post("/ui/feedback", json={**vote, "message_id": foreign["message_id"]}), 404)
    check(root.post("/ui/feedback", json={**foreign, "feedback": 1}), 404)
    check(root.delete("/ui/conversation/" + foreign["conversation_id"]), 404)
    check(root.get("/ui/user/" + B), 404)
    assert not p.conversation(root, foreign["conversation_id"]).json()
    p.query(root, "foreign", foreign["conversation_id"], status=404)
    with p.chat(root, foreign["conversation_id"]) as ws:
        checked_close(ws)
    rows = check(httpx.get(base + "/conversation/" + foreign["conversation_id"],
                           headers={"Authorization": b.headers["Authorization"]})).json()
    assert len(rows) == 1 and rows[0]["feedback"] == 0 and rows[0]["content"] == foreign["content"]
    assert len(check(root.get("/ui/get_feedback")).json()) == 6
    return dict(**result, owner_scoped_report=True, foreign_append_feedback_delete_denied=True)


def main():
    scenario = sys.argv[1]
    ui._chat_agent = p.example_agent
    ui.run_agent = observed_answer
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=8000, ws="websockets-sansio",
                                          log_level="warning", access_log=False))
    worker = Thread(target=server.run, daemon=True)
    worker.start()
    try:
        deadline = time.monotonic() + 45
        while not server.started and worker.is_alive() and time.monotonic() < deadline:
            time.sleep(0.1)
        assert server.started
        users = json.loads((PRIVATE / "test-users.json").read_text())
        name, = [user for user in users if user.startswith("phase7_")]
        with ExitStack() as stack:
            a, b, admin, root = [stack.enter_context(httpx.Client(
                base_url=p.ROOT, headers={"Authorization": p.auth_for(user, users[user])}, timeout=35
            )) for user in (A, B, name, "tigergraph")]
            if scenario == "legacy":
                check(root.post("/ui/ui-login"))
                result = legacy(root, b)
            elif scenario == "restart":
                result = restart(a, b, root)
            else:
                result = exercise(a, b, admin, root, name, users)
        print("PHASE5_RESULT", json.dumps(result), flush=True)
    finally:
        server.should_exit = True
        worker.join(timeout=20)
        assert not worker.is_alive()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc(file=sys.__stderr__)
        raise SystemExit(1) from None
