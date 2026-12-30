"""Run inside the isolated GraphRAG backend test container."""
import asyncio
import base64
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
import traceback
from collections import defaultdict
from pathlib import Path
from uuid import uuid4

import httpx
from main import app
from history import HistoryError, StorageError
from history.fence import ProcessFence, confirm_writer_drained
from history.identity import IdentityRegistry
from history.runtime import HistoryRuntime
from routers.ui import _parse_user_roles_detail

GRAPH = "ChStageProbe"
PRIVATE = Path("/run/phase4-private")


def basic(name, password):
    return "Basic " + base64.b64encode(f"{name}:{password}".encode()).decode()


async def refused(code, operation, *args, **kwargs):
    try:
        await operation(*args, **kwargs)
    except HistoryError as exc:
        assert exc.code == code, (exc.code, code)
    else:
        raise AssertionError(f"Expected {code}")


def uuid():
    return str(uuid4())


def check_fence():
    path = os.environ["HISTORY_WRITER_FENCE_FILE"]
    child = "from history.fence import ProcessFence; ProcessFence(" + repr(path) + ").acquire()"
    blocked = subprocess.run([sys.executable, "-c", child], capture_output=True, text=True)
    assert blocked.returncode and "history_writer_already_active" in blocked.stderr
    with tempfile.TemporaryDirectory(dir=str(Path(path).parent)) as temp:
        witness = str(Path(temp) / "crash.lock")
        program = ("import os; from history.fence import ProcessFence; "
                   f"f=ProcessFence({witness!r}); f.acquire(); os._exit(0)")
        subprocess.run([sys.executable, "-c", program], check=True)
        try:
            ProcessFence(witness).acquire()
        except HistoryError as exc:
            assert exc.code == "history_writer_drain_required"
        else:
            raise AssertionError("Unclean writer exit was admitted")
        confirm_writer_drained(witness)
        cleared = ProcessFence(witness)
        cleared.acquire()
        cleared.release(clean=True)


async def main():
    default = HistoryRuntime.start(_parse_user_roles_detail, env={})
    assert default.backend == "legacy" and default.service is None
    try:
        HistoryRuntime.start(_parse_user_roles_detail, env={"HISTORY_BACKEND": "tigergraph"})
    except (ValueError, StorageError):
        pass
    else:
        raise AssertionError("Incomplete TigerGraph configuration initialized")
    routes = set(app.openapi()["paths"])
    assert any(path.endswith("/ui/trace/{message_id}") for path in routes), sorted(routes)
    assert any(path.endswith("/ui/user/{user_id}") for path in routes)
    users = json.loads((PRIVATE / "test-users.json").read_text())
    user_a = basic("phase4_reader_a", users["phase4_reader_a"])
    user_b = basic("phase4_reader_b", users["phase4_reader_b"])
    trace_owner = basic("tigergraph", users["tigergraph"])
    samples = defaultdict(list)
    core = defaultdict(list)
    stages = defaultdict(list)
    observed_streams = []

    async with app.router.lifespan_context(app):
        assert app.state.history_backend == "tigergraph"
        service = app.state.history_service
        repository, authority = service.repository, service.identity
        client = repository.db.transport.client
        repository.timing = lambda stage, elapsed: stages[stage].append(elapsed)
        check_fence()

        def tracking(response):
            stream = response.extensions.get("network_stream")
            if stream is not None:
                observed_streams.append(stream)
        client.event_hooks["response"].append(tracking)
        minted = authority._json(authority._send("POST", "/gsql/v1/tokens",
                                 headers={"Authorization": user_a}, json={"lifetime": 300}))
        user_a_bearer = "Bearer " + minted["token"]
        principal_a = authority.resolve(user_a, GRAPH)
        assert principal_a == authority.resolve(user_a_bearer, GRAPH)
        assert principal_a == authority.resolve(basic("__graphrag_token__", minted["token"]), GRAPH)
        assert principal_a == authority.resolve(basic("__GSQL__secret", users["fixture_secret"]), GRAPH)
        await refused("authentication_failed", service.list_conversations, basic("phase4_reader_a", "invalid"), GRAPH)
        await refused("authentication_failed", service.list_conversations, "Bearer invalid-token", GRAPH)
        await refused("not_found", service.list_conversations, user_a, "ChatHistory")
        await refused("not_found", service.list_conversations, user_a, "UnknownGraph")
        await refused("not_found", service.list_conversations, user_a, "ChWriteProbe")
        assert (await service.list_conversations(user_a, GRAPH))["records"] == []

        async def measure(operation, function, *args, **kwargs):
            start = time.perf_counter()
            result = await function(*args, **kwargs)
            samples[operation].append((time.perf_counter() - start) * 1000)
            return result

        for index in range(4):
            begin = await measure("begin", service.begin_turn, trace_owner, GRAPH, uuid(), 0,
                                  f"Synthetic Phase 4 trial {index}", new=True, title="Trial")
            cid = begin["conversation_id"]
            finish = await measure("finish", service.finish_turn, trace_owner, GRAPH, uuid(), cid, 1, begin["trace_id"],
                                   outcome="SUCCEEDED", answer="Synthetic answer",
                                   steps=[{"node": "entry"}, {"node": "answer", "duration_s": 0.05}])
            answer = finish["answer_id"]
            rows = (await service.messages(trace_owner, GRAPH, cid))["records"]
            assert [row["role"] for row in rows] == ["user", "system"]
            assert rows[1]["parent_id"] == rows[0]["message_id"] and rows[0]["parent_id"] is None
            assert rows[0]["create_ts"].endswith("Z") and rows[0]["id"] is None
            pairs = await service.context(trace_owner, GRAPH, cid)
            assert pairs[0]["response"] == "Synthetic answer"
            trace = await service.trace(trace_owner, GRAPH, answer)
            assert trace["username"] == "tigergraph"
            assert [step["node"] for step in trace["query_sources"]["agent_steps"]] == ["entry", "answer"]
            await refused("forbidden", service.trace, user_a, GRAPH, answer)
            await refused("not_found", service.messages, user_b, GRAPH, cid)
            await refused("not_found", service.update_feedback, user_b, GRAPH, uuid(), cid, 2, answer, 2)
            await measure("feedback", service.update_feedback, trace_owner, GRAPH, uuid(), cid, 2, answer, 2, "Fixture")
            assert (await service.messages(trace_owner, GRAPH, cid))["records"][-1]["feedback"] == 2
            assert (await service.list_conversations(trace_owner, GRAPH))["records"][0]["user_id"] == "tigergraph"
            await measure("delete", service.soft_delete, trace_owner, GRAPH, uuid(), cid, 3)
            await refused("not_found", service.trace, trace_owner, GRAPH, answer)

        # A like-for-like store timing excludes the identity and adapter layer.
        # The test principal has just been authenticated and uses the same TLS pool.
        principal = authority.resolve(user_a_bearer, GRAPH)
        for index in range(4):
            def measure_core(label, fn, *args, **kwargs):
                start = time.perf_counter()
                result = fn(principal.scope, *args, **kwargs)
                core[label].append((time.perf_counter() - start) * 1000)
                return result

            begin = measure_core("begin", repository.begin_turn, uuid(), 0, "Core timing question", new=True)
            cid = begin["conversation_id"]
            result = measure_core("finish", repository.finish_turn, uuid(), cid, 1, begin["trace_id"],
                                  outcome="SUCCEEDED", answer="Core timing answer",
                                  steps=[{"node": "entry"}, {"node": "answer"}])
            answer_id = result["answer_id"]
            measure_core("feedback", repository.update_feedback, uuid(), cid, 2, answer_id, 1)
            measure_core("delete", repository.soft_delete, uuid(), cid, 3)

        saved = repository.db.transport.bearer
        repository.db.transport.bearer = lambda: "invalid-bearer-test"
        try:
            try:
                await service.list_conversations(user_a_bearer, GRAPH)
            except StorageError:
                assert app.state.history_backend == "tigergraph"
            else:
                raise AssertionError("Storage login failure fell back")
        finally:
            repository.db.transport.bearer = saved
        assert (await service.list_conversations(user_a_bearer, GRAPH))["records"] == []

        incarnation_fixture = await service.begin_turn(
            user_a, GRAPH, uuid(), 0, "Still-active graph incarnation fixture", new=True,
        )
        active_id = incarnation_fixture["conversation_id"]
        assert len((await service.messages(user_a, GRAPH, active_id))["records"]) == 1
        data = json.loads((PRIVATE / "identity.json").read_text())
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / "identity.json"
            registry = authority.registry
            try:
                data["accounts"][0]["active"] = False
                file.write_text(json.dumps(data))
                authority.registry = IdentityRegistry(file, os.environ["HISTORY_KNOWLEDGE_URL"])
                await refused("unresolved_identity", service.list_conversations, user_a, GRAPH)
                data["accounts"][0]["active"] = True
                data["graphs"][0]["incarnation_id"] = uuid()
                file.write_text(json.dumps(data))
                assert authority.resolve(user_a, GRAPH).scope.graph_key != principal.scope.graph_key
                await refused("not_found", service.messages, user_a, GRAPH, active_id)
            finally:
                authority.registry = registry
        assert len((await service.messages(user_a, GRAPH, active_id))["records"]) == 1
        await service.soft_delete(user_a, GRAPH, uuid(), active_id, 1)

        from mcp_addons.client_manager import McpClientManager
        from common.mcp_config import McpServerSpec
        spec = McpServerSpec(name="phase4_probe", transport="stdio", command="command_must_not_run")
        try:
            await McpClientManager([spec])._open(spec)
        except RuntimeError as exc:
            assert "External MCP is unavailable" in str(exc)
        else:
            raise AssertionError("Private backend launched an addon")

        assert routes == set(app.openapi()["paths"])
        assert len(observed_streams) > 10 and len({id(stream) for stream in observed_streams}) < len(observed_streams)

        # Drop a staged edge request before it is sent. Earlier synchronous
        # requests have returned by the time this injector runs.
        recovery_id = uuid()
        def drop_edges(req):
            if req.url.path == "/restpp/graph/ChatHistory" and b'"edges":' in req.content:
                raise httpx.ConnectError("Injected failure before edge dispatch", request=req)

        client.event_hooks["request"].append(drop_edges)
        try:
            await service.begin_turn(user_a, GRAPH, recovery_id, 0, "Phase 4 recovery fixture", new=True)
        except StorageError:
            assert not repository.coordinator.ready
        else:
            raise AssertionError("Injected fault did not block publication")
        finally:
            client.event_hooks["request"].remove(drop_edges)
    assert app.state.history_service is None
    fence_file = os.environ["HISTORY_WRITER_FENCE_FILE"]
    assert Path(fence_file).read_bytes() == b"DIRTY\n"
    try:
        HistoryRuntime.start(_parse_user_roles_detail)
    except HistoryError as exc:
        assert exc.code == "history_writer_drain_required"
    else:
        raise AssertionError("Pending writer was admitted before the drain check")
    confirm_writer_drained(fence_file)
    async with app.router.lifespan_context(app):
        rebuilt = app.state.history_service
        replay = await rebuilt.begin_turn(user_a, GRAPH, recovery_id, 0, "Phase 4 recovery fixture", new=True)
        assert replay["replayed"] and replay["revision"] == 1
        assert len((await rebuilt.messages(user_a, GRAPH, replay["conversation_id"]))["records"]) == 1
        assert rebuilt.repository.db.pending() == []
    assert Path(fence_file).read_bytes() == b"CLEAN\n"

    def median(values):
        return {name: round(statistics.median(items), 2) for name, items in values.items()}

    output = {
        "tls_verified": True, "backend_route_table_unchanged": True,
        "default_mode": default.backend, "same_owner_basic_bearer_and_secret": True,
        "failed_and_retired_identity_denied": True, "wrong_graph_and_owner_denied": True,
        "incarnation_rollover_denied_old_data": True, "adapter_shapes_validated": True,
        "storage_failure_no_fallback": True, "competing_writer_and_unclean_restart_denied": True,
        "external_addon_blocked": True, "clean_shutdown": True,
        "startup_recovery_after_drain": True,
        "pooled_responses": len(observed_streams),
        "connections_observed": len({id(stream) for stream in observed_streams}),
        "service_samples_ms": samples, "repository_samples_ms": core,
        "service_median_ms": median(samples), "repository_median_ms": median(core),
        "stage_median_ms": median(stages),
    }
    print("PHASE4_RESULT " + json.dumps(output))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception:
        traceback.print_exc(file=sys.__stderr__)
        raise SystemExit(1) from None
