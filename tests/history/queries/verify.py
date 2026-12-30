"""Exercise the installed queries against the disposable Phase 2B graph."""

import json
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path
from uuid import uuid4

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "schema"))
from verify import (  # noqa: E402
    CONTAINER, accepted, denied, fixture_id, fixtures, inside, request, token,
)


QUERY = "/restpp/query/ChatHistory/"
DATA = "/restpp/graph/ChatHistory"
GRAPH_KEY = fixture_id("graph-incarnation")
MISSING = fixture_id("phase3a/missing")


def scope(owner, graphs=None):
    return {"principal_key": fixture_id(f"{owner}/owner"),
            "graph_keys": [GRAPH_KEY] if graphs is None else graphs}


def call(bearer, name, expected="ok", **params):
    body = accepted(name, *request(QUERY + name, bearer=bearer, payload=params))
    rows = body["results"]
    assert len(rows) == 1, (name, rows)
    row = rows[0]
    if expected is not None:
        assert row["status"] == expected, (name, params, row)
        if expected != "ok":
            assert all(not value for key, value in row.items() if key != "status"), row
    return row


def attrs(result, key):
    return [
        {field.rsplit(".", 1)[-1]: value for field, value in vertex["attributes"].items()}
        for vertex in result[key]
    ]


def verify_existing(bearer):
    a = scope("A")
    b = scope("B")
    a_conv = fixture_id("A/conversation")
    b_conv = fixture_id("B/conversation")
    a_ans = fixture_id("A/1/answer")
    a_trace = fixture_id("A/1/trace")
    a_step = f"{a_trace}/2"
    empty_graphs = scope("A", [])
    wrong_graph = scope("A", [MISSING])
    for owner, convo in ((a, a_conv), (b, b_conv)):
        rows = call(bearer, "ch_list_conversations", **owner)
        assert [r["conversation_id"] for r in attrs(rows, "conversations")] == [convo]
        assert rows["has_more"] is False
    for owner in (empty_graphs, wrong_graph, scope("missing")):
        assert call(bearer, "ch_list_conversations", **owner)["conversations"] == []
    assert call(bearer, "ch_list_conversations", **a, before_updated_ms=1,
                before_id=MISSING)["conversations"] == []
    call(bearer, "ch_list_conversations", "invalid_argument", **a, page_size=101)
    call(bearer, "ch_list_conversations", "invalid_argument", **a, before_id=MISSING)
    print("List: both owners, empty scopes and pages, bad limit and cursor")

    first = call(bearer, "ch_get_messages", **a, conversation_id=a_conv, page_size=2)
    assert [m["sequence_no"] for m in attrs(first, "messages")] == [3, 4]
    assert first["has_more"] and first["next_before_id"] == fixture_id("A/2/question")
    second = call(bearer, "ch_get_messages", **a, conversation_id=a_conv, page_size=2,
                  before_id=first["next_before_id"])
    assert [m["sequence_no"] for m in attrs(second, "messages")] == [1, 2]
    assert second["has_more"] is False and second["next_before_id"] == ""
    assert "request_digest" not in attrs(first, "messages")[0]
    assert call(bearer, "ch_get_messages", **a, conversation_id=a_conv,
                before_id=fixture_id("A/1/question"))["messages"] == []
    assert len(call(bearer, "ch_get_messages", **b, conversation_id=b_conv)["messages"]) == 2
    call(bearer, "ch_get_messages", "invalid_argument", **a, conversation_id=a_conv, page_size=0)
    for cursor in (fixture_id("B/1/question"), MISSING):
        call(bearer, "ch_get_messages", "not_found", **a, conversation_id=a_conv, before_id=cursor)
    print("Messages: newest-first pages with ascending rows, cursor boundary and private projection")

    for name in ("ch_get_messages", "ch_get_context"):
        for owner, convo in ((a, b_conv), (b, a_conv), (wrong_graph, a_conv),
                             (empty_graphs, a_conv), (a, MISSING)):
            call(bearer, name, "not_found", **owner, conversation_id=convo)

    context = call(bearer, "ch_get_context", **a, conversation_id=a_conv)["pairs"]
    assert [p["answer_id"] for p in context] == [a_ans, fixture_id("A/2/answer")]
    branch = call(bearer, "ch_get_context", **a, conversation_id=a_conv,
                  branch_message_id=fixture_id("A/2/answer"))["pairs"]
    assert [p["answer_id"] for p in branch] == [fixture_id("A/2/answer")]
    assert call(bearer, "ch_get_context", **a, conversation_id=a_conv,
                branch_message_id=fixture_id("A/2/question"))["pairs"] == []
    assert len(call(bearer, "ch_get_context", **b, conversation_id=b_conv)["pairs"]) == 1
    for branch_id in (fixture_id("B/1/question"), MISSING):
        call(bearer, "ch_get_context", "not_found", **a,
             conversation_id=a_conv, branch_message_id=branch_id)
    print("Context: complete pairs, reconnect roots, selected branch and empty branch")

    call(bearer, "ch_get_trace", "forbidden", **a, answer_message_id=a_ans)
    trace = call(bearer, "ch_get_trace", **a, answer_message_id=a_ans, trace_allowed=True)
    assert [r["trace_id"] for r in attrs(trace, "trace")] == [a_trace]
    assert [r["step_no"] for r in attrs(trace, "steps")] == [1, 2]
    assert [r["message_id"] for r in attrs(trace, "question")] == [fixture_id("A/1/question")]
    assert [r["message_id"] for r in attrs(trace, "answer")] == [a_ans]
    subset = call(bearer, "ch_get_trace", **a, answer_message_id=a_ans,
                  trace_allowed=True, step_id=a_step)
    assert [r["step_id"] for r in attrs(subset, "steps")] == [a_step]
    call(bearer, "ch_get_trace", **b, answer_message_id=fixture_id("B/1/answer"), trace_allowed=True)
    for owner, answer in ((a, fixture_id("B/1/answer")), (b, a_ans), (wrong_graph, a_ans),
                          (empty_graphs, a_ans), (a, MISSING), (a, fixture_id("A/1/question"))):
        call(bearer, "ch_get_trace", "not_found", **owner, answer_message_id=answer, trace_allowed=True)
    for step in (f"{fixture_id('B/1/trace')}/1", f"{a_trace}/99"):
        call(bearer, "ch_get_trace", "not_found", **a, answer_message_id=a_ans,
             trace_allowed=True, step_id=step)
    expires = fixtures()[0]["CH_Trace"][a_trace]["expires_ms"]
    call(bearer, "ch_get_trace", **a, answer_message_id=a_ans, trace_allowed=True,
         min_expiry_ms=expires - 1)
    call(bearer, "ch_get_trace", "not_found", **a, answer_message_id=a_ans,
         trace_allowed=True, min_expiry_ms=expires)
    print("Trace: both owners, role, ordered steps, slash ID parameter, foreign step and expiry boundary")


def verify_boundaries(bearer):
    """Temporarily add three synthetic conversations and clean up only their generated IDs."""
    owner = scope("A")
    initial = call(bearer, "ch_list_conversations", **owner)["conversations"]
    activity = attrs({"conversations": initial}, "conversations")[0]["updated_ms"]
    long_id, tie_id, other_graph_id, other_graph_key = (str(uuid4()) for _ in range(4))
    vertices = defaultdict(dict)
    edges = {}

    def link(source, source_id, edge, target, target_id):
        edges.setdefault(source, {}).setdefault(source_id, {}).setdefault(
            edge, {}).setdefault(target, {})[target_id] = {}

    for ident, graph, updated in (
        (long_id, GRAPH_KEY, activity + 1000), (tie_id, GRAPH_KEY, activity),
        (other_graph_id, other_graph_key, activity + 2000),
    ):
        vertices["CH_Conversation"][ident] = dict(
            owner_key=owner["principal_key"], graph_key=graph, graph_name="TemporaryFixture",
            display_title="Phase 3A fixture", created_ms=activity - 10, updated_ms=updated,
            lifecycle_state="ACTIVE", revision_no=1,
        )
        link("CH_User", owner["principal_key"], "CH_OWNS", "CH_Conversation", ident)

    newest = []
    tail = ""
    # Each question points to the preceding message, including the failed turns.
    # The latest 64 messages contain no complete pairs.
    for pos in range(1, 77):
        ident = str(uuid4())
        is_answer = pos <= 12 and pos % 2 == 0
        turn = vertices["CH_Message"][tail]["turn_key"] if is_answer else str(uuid4())
        vertices["CH_Message"][ident] = dict(
            conversation_id=long_id, parent_id=tail, sequence_no=pos,
            turn_key=turn, role_name="system" if is_answer else "user",
            turn_state="" if is_answer else ("SUCCEEDED" if pos <= 12 else "FAILED"),
            content_text="Synthetic boundary fixture", created_ms=activity + pos,
            updated_ms=activity + pos, answer_flag=1 if is_answer else -1,
            sources_json="{}",
        )
        link("CH_Conversation", long_id, "CH_HAS_MESSAGE", "CH_Message", ident)
        if tail:
            link("CH_Message", ident, "CH_PREVIOUS", "CH_Message", tail)
            link("CH_Message", ident, "CH_REPLIES_TO", "CH_Message", tail)
        if is_answer:
            newest.append(ident)
        tail = ident
    vertices["CH_Conversation"][long_id].update(tail_message_id=tail, last_seq=76)

    wire = {kind: {ident: {key: {"value": value} for key, value in fields.items()}
                   for ident, fields in rows.items()} for kind, rows in vertices.items()}
    write_path = DATA + "?vertex_must_exist=true"
    try:
        loaded = accepted("Insert temporary vertices", *request(write_path, bearer=bearer,
                                                               payload={"vertices": wire}))
        linked = accepted("Insert temporary edges", *request(write_path, bearer=bearer,
                                                            payload={"edges": edges}))
        assert loaded["results"][0]["accepted_vertices"] == 79, loaded
        assert linked["results"][0]["accepted_edges"] == 229, linked
        actual = accepted("Read temporary conversation", *request(
            f"{DATA}/vertices/CH_Conversation/{long_id}", bearer=bearer))
        assert len(actual["results"]) == 1, actual
        ordered = [long_id, *sorted((tie_id, fixture_id("A/conversation")), reverse=True)]
        deadline = time.monotonic() + 10
        while True:
            visible = attrs(call(bearer, "ch_list_conversations", **owner), "conversations")
            if {r["conversation_id"] for r in visible} == set(ordered):
                break
            assert time.monotonic() < deadline, ("Temporary ownership edges not visible", visible)
            time.sleep(0.25)
        cursor = {}
        for index, target in enumerate(ordered):
            row = call(bearer, "ch_list_conversations", **owner, page_size=1, **cursor)
            selected = attrs(row, "conversations")
            assert [r["conversation_id"] for r in selected] == [target], (
                index, target, cursor, selected, actual["results"][0]["attributes"], attrs(
                    call(bearer, "ch_list_conversations", **owner), "conversations"),
            )
            assert bool(row["has_more"]) == (index + 1 < len(ordered))
            cursor = {"before_updated_ms": selected[0]["updated_ms"], "before_id": target}
        assert call(bearer, "ch_list_conversations", **owner, **cursor)["conversations"] == []
        union = scope("A", [GRAPH_KEY, other_graph_key])
        union_rows = attrs(call(bearer, "ch_list_conversations", **union), "conversations")
        assert [r["conversation_id"] for r in union_rows] == [other_graph_id, *ordered]
        assert call(bearer, "ch_get_messages", **owner, conversation_id=tie_id)["messages"] == []
        deadline = time.monotonic() + 10
        while True:
            page = call(bearer, "ch_get_messages", **owner, conversation_id=long_id,
                        page_size=100, expected=None)
            positions = [r["sequence_no"] for r in attrs(page, "messages")]
            if page["status"] == "ok" and positions == list(range(1, 77)):
                break
            assert time.monotonic() < deadline, ("Temporary message chain not visible", page["status"], positions)
            time.sleep(0.25)
        assert call(bearer, "ch_get_context", **owner, conversation_id=long_id)["pairs"] == []
        branch = call(bearer, "ch_get_context", **owner, conversation_id=long_id,
                      branch_message_id=newest[-1])["pairs"]
        assert [p["answer_id"] for p in branch] == newest[-4:]
        print("Boundary fixtures: activity and tie order, scope union, empty conversation, 64-hop stop, four-pair cap")
    finally:
        for kind in ("CH_Message", "CH_Conversation"):
            for ident in vertices[kind]:
                config = (f'url = "http://127.0.0.1:14240{DATA}/vertices/{kind}/{ident}"\n'
                          f'header = "Authorization: Bearer {bearer}"\n')
                outcome = json.loads(inside(["curl", "-fsS", "--max-time", "10",
                                             "-X", "DELETE", "--config", "-"], config))
                assert outcome["error"] is False, (kind, ident)
        assert call(bearer, "ch_list_conversations", **owner)["conversations"] == initial
        for kind in ("CH_Message", "CH_Conversation"):
            remaining = accepted(f"Verify cleanup for {kind}", *request(f"{DATA}/vertices/{kind}",
                                                                          bearer=bearer))
            remaining_ids = {row["v_id"] for row in remaining["results"]}
            assert remaining_ids.isdisjoint(vertices[kind])


def main():
    networks = json.loads(subprocess.check_output(
        ["docker", "inspect", CONTAINER, "--format", "{{json .NetworkSettings.Networks}}"],
        text=True,
    ))
    assert set(networks) == {"tg-phase2b-routed"}, "Unexpected disposable network"
    admin = "tigergraph:" + inside(["cat", "/tmp/phase2b-test-admin"]).strip()
    restricted = "phase2b_no_access:" + inside(["cat", "/tmp/phase2b-test-restricted"]).strip()
    admin_token = token(admin)
    restricted_token = token(restricted)
    for name, params in (
        ("ch_list_conversations", scope("A")),
        ("ch_get_messages", {**scope("A"), "conversation_id": fixture_id("A/conversation")}),
        ("ch_get_context", {**scope("A"), "conversation_id": fixture_id("A/conversation")}),
        ("ch_get_trace", {**scope("A"), "answer_message_id": fixture_id("A/1/answer"),
                          "trace_allowed": True}),
    ):
        denied(f"Anonymous {name}", *request(QUERY + name, payload=params))
        denied(f"No-grant {name}", *request(QUERY + name, bearer=restricted_token, payload=params))
    verify_existing(admin_token)
    if "--boundaries" in sys.argv:
        verify_boundaries(admin_token)


if __name__ == "__main__":
    main()
