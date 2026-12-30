"""Offline recovery and authenticated route validation on private fixtures."""

import json
import os
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from uuid import UUID, uuid5

import httpx
import uvicorn

PRIVATE = Path("/run/phase5-private")
p = runpy.run_path(str(PRIVATE / "phase5_probe.py"))
app, ui = p["app"], p["ui"]

from agent import agent
from agent.history_reader import HistoryReader
from history import agent_access
from history.db import StorageError
from history.fence import confirm_writer_drained
from history.legacy_source import DAY, source_file
from history.migrate_legacy import execute
from history.runtime import HistoryRuntime
from history.store import HistoryError, HistoryStore, Scope, key

OWNER = "tigergraph"
OTHER = p["USERS"][1]
GRAPH = p["GRAPH"]
CANARY = "synthetic-private-material-10a"
ACCOUNTS = json.loads((PRIVATE / "test-users.json").read_text())
REGISTRY = json.loads((PRIVATE / "identity.json").read_text())
CAPTURE = int((PRIVATE / "capture.txt").read_text())
GRAPH_KEY = next(
    row["incarnation_id"] for row in REGISTRY["graphs"] if row["name"] == GRAPH
)
PRINCIPALS = {row["username"]: row["principal_key"] for row in REGISTRY["accounts"]}
SCOPE = Scope(PRINCIPALS[OWNER], GRAPH_KEY, GRAPH)
ROOT = p["ROOT"]


def ident(label):
    return str(uuid5(UUID(REGISTRY["realm_id"]), "phase10a:" + label))


def timestamp(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


def collision():
    return key(
        HistoryStore.operation_id(SCOPE, "BEGIN", None, ident("collision-request")),
        "conversation",
    )


def seed_target():
    with closing(HistoryRuntime.start(ui._parse_user_roles_detail)) as runtime:
        repo = runtime.service.repository
        turn = repo.begin_turn(
            SCOPE, ident("collision-request"), 0, "synthetic target collision", new=True
        )
        assert turn["conversation_id"] == collision()
        repo.soft_delete(
            SCOPE, ident("collision-delete"), collision(), turn["revision"]
        )


def fixture(directory):
    archive = directory / "traces"
    archive.mkdir()
    proofs = directory / "proofs"
    proofs.mkdir(mode=0o700)
    for owner in (OWNER, OTHER):
        proof = proofs / f"{owner}.auth"
        proof.write_text(p["auth_for"](owner, ACCOUNTS[owner]), encoding="ascii")
        proof.chmod(0o600)

    sqlite = directory / "fixture.db"
    manifest = {
        "snapshot_id": ident("snapshot"),
        "captured_at": timestamp(CAPTURE),
        "owners": {
            owner: {
                "account": owner,
                "principal_key": PRINCIPALS[owner],
                "evidence": "synthetic owner proof",
            }
            for owner in (OWNER, OTHER)
        },
        "conversations": {},
    }
    base = CAPTURE - 3600
    with closing(sqlite3.connect(sqlite)) as db:
        db.executescript(
            """
            CREATE TABLE conversations(id INTEGER PRIMARY KEY, created_at DATETIME, updated_at DATETIME,
                 deleted_at DATETIME, user_id TEXT, conversation_id TEXT, name TEXT);
            CREATE TABLE messages(id INTEGER PRIMARY KEY, created_at DATETIME, updated_at DATETIME,
                 deleted_at DATETIME, conversation_id TEXT, message_id TEXT, parent_id TEXT, model_name TEXT,
                 content TEXT, role TEXT, response_time REAL, feedback INTEGER, comment TEXT);
        """
        )

        def room(label, owner=OWNER, *, bound=True, deleted=False, graph_key=GRAPH_KEY):
            cid = collision() if label == "collision" else ident(label)
            db.execute(
                "INSERT INTO conversations VALUES(NULL,?,?,?,?,?,?)",
                (
                    timestamp(base),
                    timestamp(base + 300),
                    timestamp(base + 301) if deleted else None,
                    owner,
                    cid,
                    "Fixture " + label,
                ),
            )
            if bound:
                manifest["conversations"][cid] = {
                    "owner": owner,
                    "graph": GRAPH,
                    "graph_key": graph_key,
                    "evidence": "synthetic graph provenance",
                }
            return cid

        def message(
            cid,
            label,
            *,
            parent=None,
            role="user",
            content="fixture",
            offset=10,
            feedback=0,
            comment=None,
            deleted=False,
        ):
            mid = ident(label)
            db.execute(
                "INSERT INTO messages VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    timestamp(base + offset),
                    timestamp(base + offset + 1),
                    timestamp(base + 301) if deleted else None,
                    cid,
                    mid,
                    parent,
                    "synthetic-model",
                    content,
                    role,
                    0.125,
                    feedback,
                    comment,
                ),
            )
            return mid

        def trace(cid, mid, question, answer, *, owner=OWNER, expired=False):
            when = CAPTURE - 31 * 86400 if expired else base + 45
            path = archive / (mid + ".json")
            data = {
                "message_id": mid,
                "conversation_id": cid,
                "username": owner,
                "user_query": question,
                "natural_language_response": answer,
                "timestamp": base + 40,
                "response_time": 0.125,
                "answered_question": True,
                "query_sources": {
                    "engine": "classic",
                    "token_usage": {"input_tokens": 12, "total_tokens": 18},
                    "agent_steps": [
                        {
                            "node": "generate_answer",
                            "kind": "model",
                            "duration_s": 0.11,
                            "input": {"Authorization": CANARY},
                            "output": {"reasoning": CANARY},
                        },
                        {
                            "node": "tool",
                            "tool": "graphrag__hybrid_search",
                            "duration_s": 0.02,
                            "output": {"password": CANARY},
                        },
                        {"node": CANARY, "output": {"exception": CANARY}},
                    ],
                    "debug": CANARY,
                },
            }
            path.write_text(json.dumps(data), encoding="utf-8")
            os.utime(path, ns=(when * 10**9, when * 10**9))

        first = room("owner-room")
        q1 = message(first, "q1", content="remember: imported-alpha")
        a1 = message(
            first,
            "a1",
            parent=q1,
            role="system",
            content="imported response",
            offset=15,
            feedback=1,
            comment="synthetic feedback",
        )
        branch = message(
            first,
            "branch",
            parent=q1,
            role="system",
            content="older alternative",
            offset=16,
        )
        q2 = message(first, "q2", parent=a1, content="follow-up", offset=22)
        a2 = message(
            first,
            "a2",
            parent=q2,
            role="system",
            content="final fixture reply",
            offset=35,
        )
        trace(first, a1, "remember: imported-alpha", "imported response", expired=True)
        trace(
            first, branch, "remember: imported-alpha", "older alternative", owner=OTHER
        )
        trace(first, a2, "follow-up", "final fixture reply")

        foreign = room("other-room", OTHER)
        other_q = message(foreign, "other-q", content="remember: foreign-fixture")
        other_a = message(
            foreign,
            "other-a",
            parent=other_q,
            role="system",
            content="other fixture reply",
            offset=30,
        )
        trace(
            foreign,
            other_a,
            "remember: foreign-fixture",
            "other fixture reply",
            owner=OTHER,
        )
        deleted = room("deleted-room", deleted=True)
        message(deleted, "deleted-question", deleted=True)
        room("missing-owner", "", bound=False)
        room("missing-graph", bound=False)
        room("unknown-incarnation", graph_key=ident("stale-incarnation"))
        message(room("invalid-parent"), "bad-q", parent=ident("no-parent"))
        message(room("cross-parent"), "cross-q", parent=a1)
        message(room("duplicate-1"), "duplicate-message")
        message(room("duplicate-2"), "duplicate-message")
        message(ident("absent-room"), "orphan")
        room("collision")
        db.commit()
    mappings = directory / "mappings.json"
    mappings.write_text(json.dumps(manifest), encoding="utf-8")
    return {
        "sqlite": sqlite,
        "traces": archive,
        "manifest": mappings,
        "credentials": proofs,
    }


def cli(mode, paths, *, reviewed=None, error=None):
    args = [sys.executable, "-m", "history.migrate_legacy", mode]
    for name, value in paths.items():
        args += ["--" + name, str(value)]
    if reviewed:
        args += ["--reviewed", str(reviewed)]
    result = subprocess.run(args, capture_output=True, text=True, timeout=180)
    if error:
        assert result.returncode == 2 and error in result.stderr, (
            mode,
            result.returncode,
            result.stderr,
        )
    else:
        assert result.returncode == 0, (mode, result.returncode, result.stderr)
        return json.loads(result.stdout)


def test_interrupt(paths, reviewed):
    with closing(
        HistoryRuntime.start(ui._parse_user_roles_detail, recover=False)
    ) as runtime:
        repo = runtime.service.repository
        transport = repo.db.transport
        send = transport.request
        dropped = []

        def lose_response(method, path, body, headers):
            # Inject the interruption after returning from a real database
            # vertex request and before the materialization edge request.
            verdict = send(method, path, body, headers)
            if path.endswith("new_vertex_only=true") and "CH_Message" in (
                body or {}
            ).get("vertices", {}):
                assert verdict[0] == 200 and verdict[1]["error"] is False
                dropped.extend(body["vertices"]["CH_Message"])
                raise StorageError("Synthetic materialization acknowledgement lost")
            return verdict

        transport.request = lose_response
        try:
            execute(runtime, mode="apply", reviewed=reviewed, **paths)
            raise AssertionError("Expected interrupted publication")
        except StorageError as error:
            assert "Synthetic materialization" in str(error)
        transport.request = send
        (pending,) = repo.db.pending()
        receipt = repo.db.snapshot({"CH_Operation": [pending]}).row(
            "CH_Operation", pending
        )
        assert CANARY not in receipt["plan_json"]
        cid = receipt["conversation_id"]
        view = repo.db.snapshot(
            {"CH_Conversation": [cid], "CH_Message": dropped}, links=True
        )
        assert view.row("CH_Conversation", cid)["lifecycle_state"] == "WRITING"
        assert len(view.rows["CH_Message"]) == len(dropped) and not view.links
        hidden = repo.db.query(
            "ch_get_messages",
            {
                "conversation_id": cid,
                "principal_key": receipt["principal_key"],
                "graph_keys": [GRAPH_KEY],
            },
        )
        assert hidden["status"] == "not_found" and not hidden["messages"]
        try:
            repo.recover_pending(writer_fenced=True)
            raise AssertionError("Online startup must require reviewed resume")
        except HistoryError as error:
            assert error.code == "migration_pending_requires_reviewed_resume"
        assert not repo.coordinator.ready
        return len(dropped)


def online():
    actual_builder, actual_runner = ui._chat_agent, ui.run_agent
    agent.get_llm_service = lambda _: SimpleNamespace(
        config={"llm_model": "fixture", "llm_service": "fixture"}
    )

    def select_agent(*args, **kwargs):
        grant = agent_access.current()
        if grant and grant.history_only:
            return actual_builder(*args, **kwargs)
        return p["example_agent"](*args, **kwargs)

    async def run(selected, *args, **kwargs):
        runner = actual_runner if isinstance(selected, HistoryReader) else p["answer"]
        return await runner(selected, *args, **kwargs)

    ui._chat_agent, ui.run_agent = select_agent, run
    server = uvicorn.Server(
        uvicorn.Config(
            app, host="127.0.0.1", port=8000, log_level="warning", access_log=False
        )
    )
    worker = Thread(target=server.run, daemon=True)
    worker.start()
    try:
        deadline = time.monotonic() + 45
        while not server.started and worker.is_alive() and time.monotonic() < deadline:
            time.sleep(0.1)
        assert server.started

        def client(name):
            return httpx.Client(
                base_url=ROOT,
                headers={"Authorization": p["auth_for"](name, ACCOUNTS[name])},
                timeout=35,
            )

        with client(OWNER) as a, client(OTHER) as b:
            for caller, user in ((a, OWNER), (b, OTHER)):
                response = p["assert_code"](caller.post("/ui/ui-login")).json()
                assert response["username"] == user and GRAPH in response["graphs"]
            room, other_room = ident("owner-room"), ident("other-room")
            expected = [ident(label) for label in ("q1", "a1", "branch", "q2", "a2")]
            rows = p["conversation"](a, room).json()
            assert [row["message_id"] for row in rows] == expected
            assert (rows[1]["parent_id"], rows[1]["feedback"], rows[1]["comment"]) == (
                ident("q1"),
                1,
                "synthetic feedback",
            )
            assert len(p["conversation"](b, other_room).json()) == 2
            p["conversation"](a, other_room, 404)
            p["conversation"](b, room, 404)
            p["conversation"](a, ident("deleted-room"), 404)
            p["conversation"](a, ident("cross-parent"), 404)
            trace_url = lambda label: "/ui/trace/" + ident(label)
            trace = p["assert_code"](a.get(trace_url("a2"))).json()
            assert CANARY not in json.dumps(trace)
            p["assert_code"](a.get(trace_url("a1")), 404)
            p["assert_code"](a.get(trace_url("other-a")), 404)
            p["assert_code"](b.get(trace_url("other-a")), 403)
            repo = app.state.history_service.repository
            trace_id = key("legacy-turn", room, ident("q2"))
            steps = [f"{trace_id}/1", f"{trace_id}/2"]
            view = repo.db.snapshot(
                {"CH_Trace": [trace_id], "CH_TraceStep": steps}, links=True
            )
            stored = view.row("CH_Trace", trace_id)
            deadline_ms = (CAPTURE - 3600 + 45) * 1000 + 30 * DAY
            assert stored["expires_ms"] == deadline_ms and stored["omitted_steps"] == 1
            assert [view.row("CH_TraceStep", step)["node_name"] for step in steps] == [
                "generate_answer",
                "tool",
            ]
            assert CANARY not in json.dumps(view.rows)
            p["query"](b, "recall", room, status=404)
            answer = p["query"](a, "recall", room)
            assert answer["content"] == "remember: imported-alpha"
            assert len(p["conversation"](a, room).json()) == len(rows) + 2

            def ask_history(caller, question):
                reply = p["assert_code"](
                    caller.get(
                        f"/ui/{GRAPH}/query", params={"mode": "classic", "q": question}
                    )
                ).json()
                return json.loads(reply)["content"]

            own = ask_history(a, "Show me all conversation history.")
            other = ask_history(b, "Show me all conversation history.")
            assert (
                room in own and other_room not in own and "foreign-fixture" not in own
            )
            assert (
                other_room in other
                and room not in other
                and "imported-alpha" not in other
            )
            own_detail = ask_history(a, "Show conversation " + room)
            assert (
                "imported-alpha" in own_detail and "foreign-fixture" not in own_detail
            )
            assert (
                ask_history(a, "Show conversation " + other_room) == agent_access.DENIED
            )
            return {
                "agent_history_scoped_to_each_owner": True,
                "foreign_exact_id_denied_to_agent": True,
                "owner_only_http": True,
                "protected_trace_owner_and_role": True,
                "imported_agent_context": True,
                "persisted_step_order": True,
                "original_trace_deadline_ms": deadline_ms,
                "raw_trace_canary_absent": True,
                "trace_json_files_created": len(
                    list(Path(ui.TRACE_LOGS_DIR).glob("*.json"))
                ),
            }
    finally:
        server.should_exit = True
        worker.join(timeout=20)
        assert not worker.is_alive()


def main():
    with tempfile.TemporaryDirectory(prefix="phase10a-synthetic-") as folder:
        directory = Path(folder)
        paths = fixture(directory)
        reviewed = directory / "approved.json"
        original = source_file(paths["sqlite"])
        if sys.argv[1] == "tigergraph":
            seed_target()
            dry = cli("dry-run", paths)
            assert dry["counts"] == {
                "conversations": 3,
                "tombstones": 1,
                "messages": 7,
                "traces": 2,
                "steps": 4,
            }, dry
            reasons = sorted(row["reason"] for row in dry["quarantine"])
            assert reasons == sorted(
                [
                    "missing_or_unverified_owner",
                    "missing_graph_binding",
                    "unverified_graph_binding",
                    "invalid_parent_or_role",
                    "invalid_parent_or_role",
                    "duplicate_message_id",
                    "duplicate_message_id",
                    "missing_conversation",
                    "target_identifier_conflict",
                    "trace_binding_mismatch",
                    "trace_expired_at_snapshot",
                ]
            ), reasons
            reviewed.write_text(
                json.dumps({**dry, "approval_seal": "tampered"}), encoding="utf-8"
            )
            cli("apply", paths, reviewed=reviewed, error="migration_review_required")
            reviewed.write_text(json.dumps(dry), encoding="utf-8")
            assert source_file(paths["sqlite"]) == original
            partial = test_interrupt(paths, dry)
            outcome = {
                "counts": dry["counts"],
                "quarantine_reasons": reasons,
                "tampered_approval_refused": True,
                "unpublished_partial_messages": partial,
                "startup_requires_offline_resume": True,
                "receipt": dry,
            }
        else:
            proof = json.loads((PRIVATE / "receipt.json").read_text())
            reviewed.write_text(json.dumps(proof), encoding="utf-8")
            cli("dry-run", paths, error="migration_pending_requires_reviewed_resume")
            # The dry-run refusal leaves the pending transaction and fence
            # dirty. That subprocess exited and ran only readback requests.
            confirm_writer_drained(os.environ["HISTORY_WRITER_FENCE_FILE"])
            imported = cli("apply", paths, reviewed=reviewed)
            replay = cli("apply", paths, reviewed=reviewed)
            reconciled = cli("reconcile", paths, reviewed=reviewed)
            assert (
                imported["inserted"] + imported["replayed"] == 3
                and imported["replayed"] >= 1
            )
            assert replay["inserted"] == 0 and replay["replayed"] == 3
            assert reconciled["reconciled"] == 3
            outcome = {
                "resumed_after_writer_replacement": True,
                "inserted_after_resume": imported["inserted"],
                "recovered_before_loop": 1,
                "committed_before_interruption": imported["already_committed"],
                "stable_replay_receipts": replay["replayed"],
                "reconciled_after_restart": reconciled["reconciled"],
                "routes": online(),
            }
        assert original == source_file(paths["sqlite"])
        outcome["source_sqlite_unchanged"] = True
        print("PHASE5_RESULT", json.dumps(outcome), flush=True)


if __name__ == "__main__":
    main()
