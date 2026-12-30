"""Synthetic-only staged-publication probe. No business query is installed."""

import copy
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from urllib.parse import quote
from uuid import NAMESPACE_URL, uuid4, uuid5

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from probe import accepted, call, inside, token  # noqa: E402
from verify import denied, fixture_id, fixtures  # noqa: E402

GRAPH_NAME = "ChStageProbe"
DATA = f"/restpp/graph/{GRAPH_NAME}"
QUERIES = f"/restpp/query/{GRAPH_NAME}/"
RELATIONS = {
    "CH_OWNS": ("CH_User", "CH_Conversation", "CH_OWNED_BY"),
    "CH_HAS_MESSAGE": ("CH_Conversation", "CH_Message", "CH_IN_CONVERSATION"),
    "CH_REPLIES_TO": ("CH_Message", "CH_Message", "CH_HAS_REPLY"),
    "CH_PREVIOUS": ("CH_Message", "CH_Message", "CH_NEXT"),
    "CH_HAS_TRACE": ("CH_Conversation", "CH_Trace", "CH_TRACE_OF"),
    "CH_FOR_QUESTION": ("CH_Trace", "CH_Message", "CH_QUESTION_TRACE"),
    "CH_FOR_MESSAGE": ("CH_Trace", "CH_Message", "CH_ANSWER_TRACE"),
    "CH_HAS_STEP": ("CH_Trace", "CH_TraceStep", "CH_STEP_OF"),
}
UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"


def check_id(kind, ident):
    """Check our contract and canonical format before sending an ID to TigerGraph."""
    if not isinstance(ident, str) or not 1 <= len(ident.encode("utf-8")) <= 40:
        raise ValueError(f"Invalid {kind} ID length")
    pattern = UUID + (r"/(?:[1-9][0-9]{0,2})" if kind == "CH_TraceStep" else "")
    if not re.fullmatch(pattern, ident) or ident.split("/")[0] == "00000000-0000-0000-0000-000000000000":
        raise ValueError(f"Invalid {kind} ID format")
    if kind == "CH_TraceStep" and int(ident.split("/")[1]) > 128:
        raise ValueError("Invalid step ordinal")
    return ident


def wait_for(read, expected, label):
    deadline = time.monotonic() + 8
    while (actual := read()) != expected:
        if time.monotonic() >= deadline:
            raise AssertionError(f"{label} never reached the expected state")
        time.sleep(0.1)
    return actual


def now_ms():
    return time.time_ns() // 1_000_000


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def credential():
    return token("tigergraph:" + inside(["cat", "/tmp/phase2b-test-admin"]).strip())


def raw(kind, ident, bearer):
    check_id(kind, ident)
    if kind == "CH_TraceStep":
        raise ValueError("Use the parameterized step probe for slash IDs")
    status, body = call(f"{DATA}/vertices/{kind}/{ident}", bearer)
    if status == 200 and body.get("error") is True and body.get("code") == "601":
        return None
    rows = accepted(f"Primary ID read for {kind}", status, body)["results"]
    return rows[0]["attributes"] if rows else None


def upsert(bearer, payload, flags="", *, lose_ack=False, atomic=True):
    path = DATA + "?ack=all" + flags
    if lose_ack:
        # Send and discard the server response in another process. No response
        # body or transport status becomes available to the recovery caller.
        writer = subprocess.run(
            [sys.executable, __file__, "drop-ack"], text=True,
            input=canonical({"path": path, "payload": payload, "atomic": atomic}), check=False,
        )
        assert writer.returncode == 75, "Loss simulator did not reach the transport"
        return None
    result = accepted("Synthetic upsert", *call(path, bearer, payload=payload, atomic=atomic))
    return result["results"][0]


def put(bearer, kind, ident, fields, flags="", *, lose_ack=False):
    check_id(kind, ident)
    payload = {"vertices": {kind: {ident: {key: {"value": val} for key, val in fields.items()}}}}
    return upsert(bearer, payload, flags, lose_ack=lose_ack)


def update_existing(bearer, kind, ident, fields, *, lose_ack=False):
    key_name = {"CH_Conversation": "conversation_id", "CH_Operation": "operation_id"}[kind]
    if key_name in fields:
        assert fields[key_name] == ident
        fields = {key: value for key, value in fields.items() if key != key_name}
    receipt = put(bearer, kind, ident, fields, "&update_vertex_only=true", lose_ack=lose_ack)
    if receipt is not None:
        assert receipt["accepted_vertices"] == 1, receipt


def verify_fields(record, expected):
    return record is not None and all(record.get(key) == value for key, value in expected.items())


def wait_fields(bearer, kind, ident, fields):
    wait_for(lambda: verify_fields(raw(kind, ident, bearer), fields), True, f"{kind} readback")


def get_plan(bearer, op_id):
    op = raw("CH_Operation", op_id, bearer)
    assert op is not None
    if op["operation_state"] in {"COMMITTED", "REJECTED"}:
        return op, None
    assert digest(op["plan_json"]) == op["plan_digest"], "Journal plan changed"
    return op, json.loads(op["plan_json"])


def reserve(bearer, plan, request_id, action, expected_revision):
    serial = canonical(plan)
    assert len(serial.encode()) <= 1024**2
    conv = plan["publication"]
    for value in (conv["owner_key"], conv["graph_key"], conv["conversation_id"], request_id):
        check_id("scope", value)
    scope = [conv["owner_key"], conv["graph_key"], conv["conversation_id"], action, request_id]
    op_id = str(uuid5(NAMESPACE_URL, canonical(["graph-history-stage-probe", *scope])))
    previous = raw("CH_Operation", op_id, bearer)
    if previous is not None:
        if (previous["plan_digest"] != digest(serial) or previous["expected_revision"] != expected_revision):
            raise ValueError("Request already reserved with different intent")
        return op_id
    fields = dict(principal_key=conv["owner_key"], graph_key=conv["graph_key"],
                  conversation_id=conv["conversation_id"], operation_kind=action,
                  request_id=request_id, expected_revision=expected_revision,
                  target_revision=expected_revision + 1, request_digest=digest(request_id),
                  plan_digest=digest(serial), plan_json=serial, operation_state="PREPARED",
                  result_json="{}", created_ms=now_ms(), updated_ms=now_ms())
    result = put(bearer, "CH_Operation", op_id, fields, "&new_vertex_only=true")
    assert result["accepted_vertices"] == 1, result
    wait_fields(bearer, "CH_Operation", op_id, fields)
    return op_id


def journal_end(bearer, op_id, state, result):
    fields = dict(operation_state=state, result_json=canonical(result), plan_json="", updated_ms=now_ms())
    update_existing(bearer, "CH_Operation", op_id, fields)
    wait_fields(bearer, "CH_Operation", op_id, fields)


def prepare_marker(bearer, conv):
    identity = conv["conversation_id"]
    hidden = {key: val for key, val in conv.items() if key != "conversation_id"}
    hidden.update(lifecycle_state="WRITING", revision_no=0, last_seq=0,
                  tail_message_id="", active_trace_id="")
    marker = put(bearer, "CH_Conversation", identity, hidden, "&new_vertex_only=true")
    assert marker["accepted_vertices"] == 1
    wait_fields(bearer, "CH_Conversation", identity, hidden)


def prepare_restart():
    bearer = credential()
    plan, _ = sample_plan()
    conv = plan["publication"]
    op_id = reserve(bearer, plan, str(uuid4()), "RESTART_FIXTURE", 0)
    prepare_marker(bearer, conv)
    owner = conv["owner_key"]
    owner_record = plan["vertices"]["CH_User"][owner]
    put(bearer, "CH_User", owner, owner_record)
    wait_fields(bearer, "CH_User", owner, owner_record)
    print(json.dumps({"operation_id": op_id, "conversation_id": conv["conversation_id"],
                      "state_before_restart": "WRITING", "journal": "PREPARED"}))


def resume_restart():
    bearer = credential()
    selector = quote('operation_state="PREPARED"')
    pending = accepted("Discover pending operation IDs", *call(
        f"{DATA}/vertices/CH_Operation?filter={selector}&select=operation_kind&limit=101", bearer,
    ))["results"]
    assert len(pending) < 101, "Refuse to assume the startup discovery page is complete"
    candidates = [row["v_id"] for row in pending if row["attributes"]["operation_kind"] == "RESTART_FIXTURE"]
    assert len(candidates) == 1, candidates
    operation_id = candidates[0]
    _, plan = get_plan(bearer, operation_id)
    conv = plan["publication"]
    current = raw("CH_Conversation", conv["conversation_id"], bearer)
    assert current["lifecycle_state"] == "WRITING" and current["revision_no"] == 0
    assert not same_vertices(bearer, plan), "Fixture was meant to be partial before recovery"
    answer = next(key for key, row in plan["vertices"]["CH_Message"].items() if row["role_name"] == "system")
    assert all(observation(bearer, q, conv, answer) == "hidden" for q in READS)
    outcome = recovered(bearer, operation_id)
    assert outcome == {"status": "published", "revision": 1}
    assert all(observation(bearer, q, conv, answer) == "complete" for q in READS)
    info = {"operation_id": operation_id, "conversation_id": conv["conversation_id"],
            "discovered_without_operation_id_argument": True,
            "journal_survived": True, "writing_marker_survived": True,
            "recovered_publication": outcome, "all_reads_hidden_before_recovery": True,
            "all_reads_complete_after_recovery": True}
    Path(__file__).with_name("restart-results.json").write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(info))


def raw_steps(bearer, ids):
    """Read slash IDs by primary key with the GSQL client, including their reverse links."""
    inputs = "\n".join(f'  @@step_ids += "{check_id("CH_TraceStep", step)}";' for step in ids)
    query = f"""INTERPRET QUERY () FOR GRAPH {GRAPH_NAME} SYNTAX v2 {{
  SetAccum<STRING> @@step_ids, @@reverse_links;
{inputs}
  Steps = to_vertex_set(@@step_ids, "CH_TraceStep");
  Traces = SELECT t FROM Steps:s -(CH_STEP_OF>)- CH_Trace:t
           ACCUM @@reverse_links += s.step_id + "|" + t.trace_id;
  PRINT Steps AS steps, @@reverse_links AS links;
}}"""
    invocation = 'gsql -u tigergraph -p "$(cat /tmp/phase2b-test-admin)" -g ChStageProbe ' + f"'{query}'\n"
    answer = json.loads(inside(["bash", "-ic", "bash"], invocation))
    assert answer["error"] is False, answer
    row = answer["results"][0]
    return {v["v_id"]: v["attributes"] for v in row["steps"]}, set(row["links"])


def wire_vertices(vertices):
    return {kind: {check_id(kind, key): {name: {"value": value} for name, value in attrs.items()}
                   for key, attrs in rows.items()} for kind, rows in vertices.items()}


def wire_edges(plan):
    vertices = plan["vertices"]
    owner = plan["publication"]["owner_key"]
    conv = plan["publication"]["conversation_id"]

    def validate_endpoint(kind, ident):
        check_id(kind, ident)
        if kind == "CH_Conversation":
            valid = ident == conv
        elif kind == "CH_User":
            valid = ident == owner and ident in vertices.get(kind, {})
        else:
            attrs = vertices.get(kind, {}).get(ident, {})
            valid = (attrs.get("trace_id") in vertices.get("CH_Trace", {})
                     if kind == "CH_TraceStep" else attrs.get("conversation_id") == conv)
        if not valid:
            raise ValueError(f"Undeclared or foreign endpoint of type {kind}")

    outgoing = {}
    for start, sid, edge, end, eid in plan["edges"]:
        if edge not in RELATIONS or RELATIONS[edge][:2] != (start, end):
            raise ValueError("Invalid edge type or direction")
        validate_endpoint(start, sid)
        validate_endpoint(end, eid)
        if edge in {"CH_REPLIES_TO", "CH_PREVIOUS"}:
            source, target = vertices["CH_Message"][sid], vertices["CH_Message"][eid]
            if source["sequence_no"] <= target["sequence_no"]:
                raise ValueError("Non-monotonic reply or chronological edge")
        outgoing.setdefault(start, {}).setdefault(sid, {}).setdefault(
            edge, {}).setdefault(end, {})[eid] = {}
    return outgoing


def same_vertices(bearer, plan):
    for kind, rows in plan["vertices"].items():
        if kind == "CH_TraceStep":
            found, _ = raw_steps(bearer, rows)
            if not all(verify_fields(found.get(ident), attrs) for ident, attrs in rows.items()):
                return False
        elif not all(verify_fields(raw(kind, ident, bearer), attrs) for ident, attrs in rows.items()):
            return False
    return True


def verify_edges(bearer, plan):
    def add(kind, ident, edge, end, eid):
        expected.setdefault((kind, ident), set()).add((edge, end, eid))

    expected = {}
    for start, sid, edge, end, eid in plan["edges"]:
        add(start, sid, edge, end, eid)
        add(end, eid, RELATIONS[edge][2], start, sid)
    for (kind, ident), wanted in expected.items():
        if kind == "CH_TraceStep":
            _, links = raw_steps(bearer, [ident])
            assert links == {f"{ident}|{eid}" for _, _, eid in wanted}
            continue
        path = f"{DATA}/edges/{kind}/{quote(ident, safe='')}"
        result = accepted("Fixture edge readback", *call(path, bearer))["results"]
        actual = {(r["e_type"], r["to_type"], r["to_id"]) for r in result}
        assert actual == wanted, (kind, ident, actual, wanted)


def authorized_state(record, op):
    return verify_fields(record, {"owner_key": op["principal_key"], "graph_key": op["graph_key"]})


def recovered(bearer, op_id, *, lose_publish_ack=False):
    """Run only while the synthetic harness owns the single-writer permit."""
    op, plan = get_plan(bearer, op_id)
    current = raw("CH_Conversation", op["conversation_id"], bearer)
    if current is not None and current["lifecycle_state"] == "DELETED":
        assert authorized_state(current, op)
        if op["operation_state"] == "COMMITTED" and op["operation_kind"] == "DELETE":
            return {"status": "deleted", "revision": current["revision_no"]}
        result = {"status": "denied_deleted"}
        if op["operation_state"] not in {"COMMITTED", "REJECTED"}:
            journal_end(bearer, op_id, "REJECTED", result)
        return result
    if op["operation_state"] == "COMMITTED":
        assert authorized_state(current, op)
        return {**json.loads(op["result_json"]), "replayed": True}
    assert plan is not None and authorized_state(current, op)
    publication = plan["publication"]
    target = op["target_revision"]
    conv_id = op["conversation_id"]
    if current["lifecycle_state"] == "ACTIVE" and current["revision_no"] == target:
        assert verify_fields(current, publication) and same_vertices(bearer, plan)
        verify_edges(bearer, plan)
        result = {"status": "published", "revision": target}
    else:
        assert current["lifecycle_state"] == "WRITING" and current["revision_no"] == op["expected_revision"]
        forward_edges = wire_edges(plan)
        if not same_vertices(bearer, plan):
            upsert(bearer, {"vertices": wire_vertices(plan["vertices"])})
        wait_for(lambda: same_vertices(bearer, plan), True, "All staged vertices")
        result = upsert(bearer, {"edges": forward_edges}, "&vertex_must_exist=true", atomic=False)
        assert result["accepted_edges"] == len(plan["edges"]), result
        verify_edges(bearer, plan)
        update_existing(bearer, "CH_Conversation", conv_id, publication, lose_ack=lose_publish_ack)
        if lose_publish_ack:
            # Stop the writer before graph verification or receipt finalization.
            return {"status": "unknown"}
        wait_fields(bearer, "CH_Conversation", conv_id, publication)
        result = {"status": "published", "revision": target}
    journal_end(bearer, op_id, "COMMITTED", result)
    return result


def sample_plan():
    kinds, edges = fixtures()
    owner = fixture_id("A/owner")
    conv = fixture_id("A/conversation")
    prompt = fixture_id("A/1/question")
    answer = fixture_id("A/1/answer")
    complete = fixture_id("A/1/trace")
    pending = fixture_id("A/2/question")
    running = fixture_id("A/2/trace")
    selected = {
        "CH_User": [owner], "CH_Message": [prompt, answer, pending],
        "CH_Trace": [complete, running], "CH_TraceStep": [f"{complete}/1", f"{complete}/2"],
    }
    replacements = {value: str(uuid4()) for value in (
        owner, conv, prompt, answer, complete, pending, running, fixture_id("graph-incarnation"),
    )}
    replacements.update({step: f"{replacements[complete]}/{n}"
                         for n, step in enumerate(selected["CH_TraceStep"], 1)})

    def replace(attrs):
        return {key: replacements.get(value, value) for key, value in attrs.items()}

    vertices = {kind: {replacements[ident]: replace(kinds[kind][ident]) for ident in subset}
                for kind, subset in selected.items()}
    current_ms = now_ms()
    vertices["CH_Message"][replacements[pending]]["turn_state"] = "RUNNING"
    vertices["CH_Trace"][replacements[complete]]["expires_ms"] = current_ms + 30 * 86400000
    vertices["CH_Trace"][replacements[running]].update(
        answer_message_id="", trace_state="RUNNING", finished_ms=0, expires_ms=0, latency_s=0,
        kept_steps=0,
    )
    publication = replace(kinds["CH_Conversation"][conv])
    publication.update(conversation_id=replacements[conv], revision_no=1, last_seq=3,
                       active_trace_id=replacements[running], tail_message_id=replacements[pending])
    links = [(src, replacements[sid], rel, dst, replacements[eid]) for src, sid, rel, dst, eid in edges
             if sid in replacements and eid in replacements]
    return {"publication": publication, "vertices": vertices, "edges": links}, replacements[answer]


def query_read(bearer, name, conv, answer):
    params = dict(principal_key=conv["owner_key"], graph_keys=[conv["graph_key"]], read_committed=True)
    if name in {"ch_get_messages", "ch_get_context"}:
        params["conversation_id"] = conv["conversation_id"]
    if name == "ch_get_trace":
        params.update(answer_message_id=answer, trace_allowed=True)
    response = accepted(name, *call(QUERIES + name, bearer, payload=params))
    row = response["results"][0]
    if name == "ch_get_trace":
        if row["status"] == "ok":
            assert len(row["trace"]) == len(row["answer"]) == len(row["question"]) == 1
        else:
            assert not any(row[key] for key in ("trace", "answer", "question", "steps"))
    return row


READS = {
    "ch_list_conversations": ("conversations", 1), "ch_get_messages": ("messages", 3),
    "ch_get_context": ("pairs", 1), "ch_get_trace": ("steps", 2),
}


def observation(bearer, name, conv, answer, stats=None):
    row = query_read(bearer, name, conv, answer)
    array, size = READS[name]
    count = len(row[array])
    if count == size:
        assert row["status"] == "ok", (name, row["status"])
        order_check = {
            "ch_get_messages": ("Rows.sequence_no", [1, 2, 3]),
            "ch_get_trace": ("Steps.step_no", [1, 2]),
        }.get(name)
        if order_check:
            key, expected = order_check
            ordinals = [r["attributes"][key] for r in row[array]]
            assert sorted(ordinals) == expected, (name, ordinals)
            if stats is not None and ordinals != expected:
                stats["out_of_order"] += 1
        return "complete"
    assert count == 0, (name, count, size)
    assert row["status"] == ("ok" if name == "ch_list_conversations" else "not_found"), row
    return "hidden"


def process_recovery(op_id, action):
    child = subprocess.run([sys.executable, __file__, action, op_id],
                           text=True, capture_output=True, check=True, timeout=90)
    return json.loads(child.stdout)


def verify_validation(bearer, plan):
    wire_edges(plan)
    checked = 0
    for kind, ident in (("CH_Message", ""), ("CH_Message", "z" * 16385),
                        ("CH_Message", str(uuid4()).upper()), ("CH_Message", str(uuid4()) + "\x00"),
                        ("CH_TraceStep", f"{uuid4()}/01"), ("CH_TraceStep", f"{uuid4()}/129")):
        try:
            check_id(kind, ident)
        except ValueError:
            checked += 1
        else:
            raise AssertionError("Invalid ID was accepted")
    foreign = copy.deepcopy(plan)
    message = next(iter(foreign["vertices"]["CH_Message"]))
    foreign["vertices"]["CH_Message"][message]["conversation_id"] = str(uuid4())
    try:
        wire_edges(foreign)
    except ValueError:
        checked += 1
    else:
        raise AssertionError("Cross-conversation endpoint was accepted")
    # Show engine behavior with an absent endpoint even if the service precheck is bypassed.
    source = next(iter(plan["vertices"]["CH_Message"]))
    missing = str(uuid4())
    attempted = {"edges": {"CH_Message": {source: {"CH_REPLIES_TO": {"CH_Message": {missing: {}}}}}}}
    status, reply = call(DATA + "?ack=all&vertex_must_exist=true", bearer, payload=attempted)
    receipt = reply.get("results", [{}])[0] if reply.get("results") else {}
    assert reply.get("error") is True or receipt["accepted_edges"] == 0, (status, reply)
    edge_result = {"http": status, "error": reply.get("error"),
                   "accepted_edges": receipt.get("accepted_edges")}
    assert raw("CH_Message", missing, bearer) is None, "Endpoint guard created a placeholder"
    actual = accepted("Check source edges", *call(f"{DATA}/edges/CH_Message/{source}", bearer))
    assert all(r["to_id"] != missing for r in actual["results"]), "Invalid edge persisted"
    no_conversation = str(uuid4())
    status, reply = call(DATA + "?ack=all&update_vertex_only=true", bearer, payload={
        "vertices": {"CH_Conversation": {no_conversation: {"lifecycle_state": {"value": "ACTIVE"}}}},
    })
    receipt = reply.get("results", [{}])[0] if reply.get("results") else {}
    assert reply.get("error") is True or receipt["accepted_vertices"] == 0
    assert raw("CH_Conversation", no_conversation, bearer) is None
    return {"rejected_inputs": checked, "missing_edge": edge_result,
            "missing_update_http": status, "placeholder_absent": True}


def main():
    bearer = credential()
    plan, answer = sample_plan()
    conv = plan["publication"]
    identity = conv["conversation_id"]
    request_id = str(uuid4())
    op_id = reserve(bearer, plan, request_id, "MATERIALIZE", 0)
    assert reserve(bearer, plan, request_id, "MATERIALIZE", 0) == op_id
    conflict = copy.deepcopy(plan)
    conflict["publication"]["display_title"] = "Conflicting synthetic intent"
    try:
        reserve(bearer, conflict, request_id, "MATERIALIZE", 0)
    except ValueError:
        pass
    else:
        raise AssertionError("Conflicting reservation accepted")
    restricted = token("phase2b_no_access:" + inside(["cat", "/tmp/phase2b-test-restricted"]).strip())
    denied("No-grant journal read", *call(f"{DATA}/vertices/CH_Operation/{op_id}", restricted))
    prepare_marker(bearer, conv)

    # Deliberately omit both trace steps. The transport discards its reply.
    partial = copy.deepcopy(plan)
    del partial["vertices"]["CH_TraceStep"]
    partial["edges"] = [edge for edge in partial["edges"] if edge[2] != "CH_HAS_STEP"]
    upsert(bearer, {"vertices": wire_vertices(partial["vertices"])}, lose_ack=True)
    wait_for(lambda: same_vertices(bearer, partial), True, "Synthetic partial vertices")
    partial_links = upsert(bearer, {"edges": wire_edges(partial)}, "&vertex_must_exist=true", atomic=False)
    assert partial_links["accepted_edges"] == len(partial["edges"])
    verify_edges(bearer, partial)
    assert not same_vertices(bearer, plan), "Partial materialization passed readback"
    validation = verify_validation(bearer, plan)

    samples = {name: {"hidden": 0, "complete": 0, "out_of_order": 0} for name in READS}
    stop = Event()

    def reader(name):
        while not stop.is_set():
            state = observation(bearer, name, conv, answer, samples[name])
            samples[name][state] += 1
            stop.wait(0.05)

    with ThreadPoolExecutor(max_workers=len(READS)) as pool:
        readers = [pool.submit(reader, name) for name in READS]
        try:
            wait_for(lambda: all(row["hidden"] > 0 for row in samples.values()), True, "Concurrent hidden reads")
            assert process_recovery(op_id, "publish-without-ack") == {"status": "unknown"}
            # A different process receives only the operation ID. The plan and
            # previous revision are recovered from TigerGraph.
            wait_fields(bearer, "CH_Conversation", identity, conv)
            assert raw("CH_Operation", op_id, bearer)["operation_state"] == "PREPARED"
            assert process_recovery(op_id, "recover") == {"status": "published", "revision": 1}
            assert process_recovery(op_id, "recover") == {"status": "published", "revision": 1, "replayed": True}
            wait_for(lambda: all(row["complete"] > 0 for row in samples.values()), True, "Concurrent published reads")
        finally:
            stop.set()
            for future in readers:
                future.result()
    receipt = raw("CH_Operation", op_id, bearer)
    assert receipt["plan_json"] == "" and receipt["operation_state"] == "COMMITTED"

    # Stage a second revision on an existing active conversation. Old messages
    # and trace remain physically present while the ordinary reads are hidden.
    next_plan = copy.deepcopy(plan)
    next_plan["publication"].update(revision_no=2, display_title="Revised synthetic title")
    edit_id = reserve(bearer, next_plan, str(uuid4()), "METADATA", 1)
    update_existing(bearer, "CH_Conversation", identity, {"lifecycle_state": "WRITING"})
    wait_fields(bearer, "CH_Conversation", identity, {"lifecycle_state": "WRITING", "revision_no": 1})
    assert all(observation(bearer, q, conv, answer) == "hidden" for q in READS)
    assert process_recovery(edit_id, "recover") == {"status": "published", "revision": 2}

    late = {"publication": {**next_plan["publication"], "revision_no": 3}, "vertices": {}, "edges": []}
    late_answer = str(uuid4())
    late["vertices"]["CH_Message"] = {late_answer: {"conversation_id": identity}}
    late_id = reserve(bearer, late, str(uuid4()), "LATE_FINISH_PROBE", 2)
    deleted = dict(lifecycle_state="DELETED", revision_no=3, deleted_ms=now_ms(), active_trace_id="")
    update_existing(bearer, "CH_Conversation", identity, deleted)
    wait_fields(bearer, "CH_Conversation", identity, deleted)
    assert process_recovery(late_id, "recover") == {"status": "denied_deleted"}
    assert process_recovery(late_id, "recover") == {"status": "denied_deleted"}
    assert raw("CH_Message", late_answer, bearer) is None
    assert same_vertices(bearer, plan)
    assert all(observation(bearer, q, conv, answer) == "hidden" for q in READS)
    assert verify_fields(raw("CH_Conversation", identity, bearer), deleted)
    report = {"graph": GRAPH_NAME, "operation_id": op_id, "conversation_id": identity, "validation": validation,
              "partial_step_count": 0, "partial_forward_links": len(partial["edges"]),
              "lost_acks": ["partial vertex write", "single vertex publication"],
              "durable_receipt": {"operation_state": "COMMITTED", "plan_cleared": True},
              "reader_responses": samples, "active_revisions": [1, 2], "deleted_revision": 3,
              "phase3a_reads_hidden_during_restage": 4, "phase3a_reads_hidden_after_deletion": 4,
              "late_completion_denied_twice": True, "late_answer_absent": True,
              "equivalent_reservation_replayed": True, "conflicting_reservation_denied": True,
              "no_grant_journal_read_denied": True}
    Path(__file__).with_name("results.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report))


if __name__ == "__main__":
    if len(sys.argv) == 1:
        main()
    elif sys.argv[1] == "prepare-restart":
        prepare_restart()
    elif sys.argv[1] == "resume-restart":
        resume_restart()
    elif sys.argv[1] == "drop-ack":
        row = json.load(sys.stdin)
        assert row["path"].startswith(DATA + "?")
        options = [f'url = "http://127.0.0.1:14240{row["path"]}"',
                   'header = "Authorization: Bearer ' + credential() + '"',
                   'header = "Content-Type: application/json"',
                   "data-binary = " + json.dumps(canonical(row["payload"]))]
        if row["atomic"]:
            options.append('header = "gsql-atomic-level: atomic"')
        inside(["curl", "--silent", "--show-error", "--max-time", "20", "--output", "/dev/null",
                "--config", "-"], "\n".join(options) + "\n")
        os._exit(75)
    elif len(sys.argv) == 3 and sys.argv[1] in {"recover", "publish-without-ack"}:
        print(json.dumps(recovered(credential(), check_id("CH_Operation", sys.argv[2]),
                                   lose_publish_ack=sys.argv[1] == "publish-without-ack")))
    else:
        raise SystemExit("Unexpected synthetic probe command")
