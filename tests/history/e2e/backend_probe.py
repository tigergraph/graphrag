"""Validation-only backend launcher and offline synthetic import."""

import json
import os
import runpy
import sys
import tempfile
from pathlib import Path

import certifi

PRIVATE = Path("/run/phase5-private")
bundle = Path("/tmp/phase10b-ca.pem")
bundle.write_bytes(
    Path(certifi.where()).read_bytes() + b"\n" + (PRIVATE / "ca.pem").read_bytes()
)
os.environ["REQUESTS_CA_BUNDLE"] = str(bundle)


def migrate():
    migration = runpy.run_path(str(PRIVATE / "migration_probe.py"))
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        paths = migration["fixture"](root)
        migration["seed_target"]()
        cli = migration["cli"]
        dry = cli("dry-run", paths)
        report = root / "approved.json"
        report.write_text(json.dumps(dry), encoding="utf-8")
        applied = cli("apply", paths, reviewed=report)
        reconciled = cli("reconcile", paths, reviewed=report)
    assert applied["inserted"] == reconciled["reconciled"] == 3
    receipt = {
        name: migration["ident"](name) for name in ("owner-room", "other-room", "a2")
    }
    print(
        "PHASE10B_IMPORT",
        json.dumps({"receipt": receipt, "counts": applied["counts"]}),
        flush=True,
    )


def serve():
    import uvicorn
    from main import app

    if os.getenv("PHASE10B_STRUCTURAL_FIXTURE") == "1":
        from types import SimpleNamespace

        from agent import agent

        # Supply only a pyTigerGraph API example. The fixture contains no
        # answer data. The real provider maps, plans and generates the call.
        doc = SimpleNamespace(
            page_content=(
                "Use getVerticesById('PhaseTenBook', 'demo') to read the attributes "
                "of one PhaseTenBook. Read the book_title attribute of the returned vertex."
            )
        )
        agent.get_embedding_store = lambda graph: SimpleNamespace(
            conn=SimpleNamespace(graphname=graph),
            list_registered_documents=lambda **_: [
                {"function_header": "getVerticesById"}
            ],
            retrieve_similar=lambda *args, **kwargs: [doc],
        )

    if os.getenv("PHASE10B_DETERMINISTIC") == "1":
        from types import SimpleNamespace
        from agent import agent
        from agent.history_reader import HistoryReader
        from common.py_schemas.schemas import GraphRAGResponse
        from history import agent_access
        from history.diagnostics import observe, trace_engine
        from routers import ui

        build, execute = ui._chat_agent, ui.run_agent
        agent.get_llm_service = lambda _: SimpleNamespace(
            config={"llm_model": "fixture", "llm_service": "fixture"}
        )

        def select(*args, **kwargs):
            grant = agent_access.current()
            if grant and grant.history_only:
                return build(*args, **kwargs)
            return None

        async def run(agent_instance, question, pairs, graph, socket, **kwargs):
            if isinstance(agent_instance, HistoryReader):
                return await execute(
                    agent_instance, question, pairs, graph, socket, **kwargs
                )
            trace_engine("classic")
            observe("generate_answer", 0.02, kind="answer")
            answer = question
            if question == "What marker did I give you?":
                answer = next(
                    (
                        entry["query"]
                        for entry in reversed(pairs)
                        if "Phase Ten" in entry["query"]
                    ),
                    "Fixture marker unavailable",
                )
            return GraphRAGResponse(
                natural_language_response=answer,
                answered_question=True,
                response_type="message",
                query_sources={},
            )

        ui._chat_agent, ui.run_agent = select, run
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=8000,
        log_level="warning",
        access_log=False,
        ws="websockets-sansio",
    )


if __name__ == "__main__":
    if sys.argv[1:] == ["migrate"]:
        migrate()
    else:
        serve()
