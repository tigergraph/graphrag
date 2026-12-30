"""Exercise only the private disposable fixture. Never log test passwords or tokens."""
import json
import runpy
import shutil
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[3]
runner = runpy.run_path(str(ROOT / "tests/history/chat/run_validation.py"))
inside = runner["probe"]["inside"]


def statement(query):
    credentials = "tigergraph:" + inside(["cat", "/tmp/phase2b-test-admin"]).strip()
    return inside(["curl", "-sS", "-K", "-"],
                  'url = "http://127.0.0.1:14240/gsql/v1/statements"\nuser = ' + json.dumps(credentials)
                  + '\nheader = "Content-Type: text/plain"\ndata-binary = ' + json.dumps(query) + '\n')


@contextmanager
def graph_admin():
    """Grant only on ChStageProbe, to a new random synthetic account."""
    name = "phase7_" + uuid4().hex[:12]
    password = "P7x!" + uuid4().hex[:16]
    assert name not in statement("SHOW USER")
    try:
        admin = "tigergraph:" + inside(["cat", "/tmp/phase2b-test-admin"]).strip()
        status, data = runner["probe"]["request"]("/gsql/v1/users", basic=admin,
                                                   payload={"username": name, "password": password})
        assert status == 201 and not data.get("error")
        assert name in statement("SHOW USER"), "Synthetic account was not created"
        statement(f"GRANT ROLE admin ON GRAPH ChStageProbe TO {name}")
        block = statement("SHOW USER").split("Name: " + name)[1].split("Name:")[0]
        assert "Graph 'ChStageProbe' Roles: admin" in block and "superuser" not in block, "Grant not applied"
        yield name, password
    finally:
        if name in statement("SHOW USER"):
            statement(f"DROP USER {name}")
            assert name not in statement("SHOW USER"), "Synthetic admin cleanup failed"


def prepare(private):
    users = private / "test-users.json"
    registry = private / "identity.json"
    identities = json.loads(registry.read_text())
    name, password = account
    identities["accounts"].append(dict(username=name, principal_key=str(uuid4()),
                                       generation_id=str(uuid4()), active=True))
    registry.write_text(json.dumps(identities))
    users.write_text(json.dumps({**json.loads(users.read_text()), name: password}))
    shutil.copyfile(ROOT / "tests/history/chat/route_probe.py", private / "phase5_probe.py")


if __name__ == "__main__":
    isolated = json.loads(runner["docker"]("network", "inspect", runner["NET"], capture=True))[0]
    assert {item["Name"] for item in isolated["Containers"].values()} == {"tg-phase2b-history"}
    if "--fixture-only" in sys.argv:
        with graph_admin():
            print("Ephemeral graph admin verified")
        sys.exit()
    with tempfile.TemporaryDirectory(prefix="graphrag-phase7-build-") as folder:
        image = runner["build"](Path(folder) / "backend", phase="phase7")
        frontend = runner["build_ui"](Path(folder) / "frontend", image["git_head"], phase="phase7")
    if "--build-only" not in sys.argv:
        with graph_admin() as account:
            runner["run"](image, frontend, phase="phase7", prepare=prepare)
