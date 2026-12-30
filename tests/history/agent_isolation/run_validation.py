"""Run on the disposable, private Community instance using the fork build harness."""
import json
from contextlib import contextmanager
from pathlib import Path
import runpy
import shutil
import sys
import tempfile
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[3]
fixture = runpy.run_path(str(ROOT / "tests/history/auth/run_validation.py"))
runner, statement = fixture["runner"], fixture["statement"]
live = runpy.run_path(str(ROOT / "tests/history/traces/run_validation.py"))["prepare"]
probe = runner["probe"]
GRAPH = "PhaseEightBooks"
USERS = ("phase4_reader_a", "phase4_reader_b")


def provision():
    net = json.loads(runner["docker"]("network", "inspect", runner["NET"], capture=True))[0]
    assert {entry["Name"] for entry in net["Containers"].values()} == {"tg-phase2b-history"}
    admin = "tigergraph:" + probe["inside"](["cat", "/tmp/phase2b-test-admin"]).strip()
    path = "/gsql/v1/schema/graphs/" + GRAPH
    status, schema = probe["request"](path, basic=admin)
    if schema.get("error") is not False:
        statement("CREATE GRAPH PhaseEightBooks()")
        status, schema = probe["request"](path, basic=admin)
    assert status == 200 and schema["results"]["GraphName"] == GRAPH
    if not schema["results"]["VertexTypes"]:
        output = statement("""USE GRAPH PhaseEightBooks
CREATE SCHEMA_CHANGE JOB phase8_books FOR GRAPH PhaseEightBooks {
  ADD VERTEX Phase8Book (PRIMARY_ID book_id STRING, book_title STRING) WITH primary_id_as_attribute="true";
}
RUN SCHEMA_CHANGE JOB phase8_books""")
        status, schema = probe["request"](path, basic=admin)
        if not schema["results"]["VertexTypes"]:
            raise RuntimeError(output[:300])
    assert [v["Name"] for v in schema["results"]["VertexTypes"]] == ["Phase8Book"]
    token = probe["token"](admin)
    row = "/restpp/graph/PhaseEightBooks/vertices/Phase8Book/demo"
    status, data = probe["request"](row, bearer=token)
    if not data.get("results"):
        probe["accepted"]("Insert book", *probe["request"]("/restpp/graph/PhaseEightBooks", bearer=token,
                          payload={"vertices":{"Phase8Book":{"demo":{"book_title":{"value":"Synthetic Atlas"}}}}}))
    assert probe["request"](row, bearer=token)[1]["results"][0]["attributes"]["book_title"] == "Synthetic Atlas"
    print("Dedicated knowledge fixture ready")


@contextmanager
def readers():
    granted = []
    try:
        for name in USERS:
            info = statement("SHOW USER").split("Name: " + name)[1].split("Name:")[0]
            assert GRAPH not in info
            result = statement(f"GRANT ROLE queryreader ON GRAPH {GRAPH} TO {name}")
            assert "Successfully granted" in result
            granted.append(name)
        yield
    finally:
        for name in granted:
            statement(f"REVOKE ROLE queryreader ON GRAPH {GRAPH} FROM {name}")
            assert GRAPH not in statement("SHOW USER").split("Name: " + name)[1].split("Name:")[0]


def prepare(private):
    registry = private / "identity.json"
    data = json.loads(registry.read_text())
    data["graphs"].append(dict(name=GRAPH, active=True, incarnation_id=str(uuid4())))
    registry.write_text(json.dumps(data))
    shutil.copyfile(ROOT / "tests/history/chat/route_probe.py", private / "phase5_probe.py")
    # Only this demonstration vertex is reachable over the test knowledge proxy.
    conf = private.parent / "proxy/default.conf"
    conf.write_text(conf.read_text().replace("location = /restpp/version",
        "location = /gsql/v1/udt/tuples { if ($args != 'graph=PhaseEightBooks') { return 404; } "
        "limit_except GET { deny all; } proxy_pass http://phase4_graph; }\n    "
        "location ~ ^/restpp/graph/PhaseEightBooks/vertices/Phase8Book(/demo)?$ { "
        "limit_except GET { deny all; } proxy_pass http://phase4_graph; }\n    location = /restpp/version"),
        encoding="utf-8", newline="\n")
    return "--offline" not in sys.argv and live(private)


if __name__ == "__main__":
    provision()
    if "--fixture-only" in sys.argv:
        sys.exit()
    with tempfile.TemporaryDirectory(prefix="graphrag-phase8-") as folder:
        backend = runner["build"](Path(folder) / "backend", "phase8")
        ui = runner["build_ui"](Path(folder) / "ui", backend["git_head"], "phase8")
    with readers():
        runner["run"](backend, ui, phase="phase8", prepare=prepare)
