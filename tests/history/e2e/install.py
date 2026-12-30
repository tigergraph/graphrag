"""Install and verify the complete current history schema on the fresh test database."""

import json
import re
import runpy
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[3]
TARGET = "tg-phase10b-history"
NET = "tg-phase10b-private"
sys.path.insert(0, str(ROOT / "tests/history/schema"))
import verify

verify.CONTAINER = TARGET
docker = runpy.run_path(str(ROOT / "tests/history/chat/run_validation.py"))["docker"]
QUERIES = [
    "ch_list_conversations",
    "ch_get_messages",
    "ch_get_context",
    "ch_get_trace",
    "ch_write_snapshot",
    "ch_pending_operations",
    "ch_retention",
]


def ensure_target():
    info = json.loads(docker("inspect", TARGET, capture=True))[0]
    assert info["Config"]["Labels"]["graphrag.phase"] == "10b"
    assert info["Config"]["Image"] == "tigergraph/community:4.2.2"
    assert not info["HostConfig"]["PortBindings"]
    assert set(info["NetworkSettings"]["Networks"]) == {NET}
    assert len(info["Mounts"]) == 1 and info["Mounts"][0]["Name"] == "tg-phase10b-data"
    return info


def shell(script, seconds=600):
    completed = subprocess.run(
        ["docker", "exec", "-i", TARGET, "bash", "-ic", "bash"],
        input=script.encode(),
        capture_output=True,
        timeout=seconds,
    )
    if completed.returncode:
        raise RuntimeError(
            f"Private history command failed (exit {completed.returncode})"
        )
    return completed.stdout.decode(errors="replace")


def command(statement, *, history=False):
    env = 'pw="$(cat /tmp/phase2b-test-admin)"\n'
    flag = "-g ChatHistory " if history else ""
    return shell(env + f'gsql -u tigergraph -p "$pw" {flag}{statement}\n')


def install():
    ensure_target()
    for _ in range(90):
        try:
            status = shell("gadmin status", 45)
            if re.search(r"\|\s+GSQL\s+\|\s+Online", status) and re.search(
                r"\|\s+RESTPP\s+\|\s+Online", status
            ):
                break
        except RuntimeError:
            pass
        time.sleep(3)
    else:
        raise RuntimeError("Private database startup timed out")
    bootstrap = shell((ROOT / "tests/history/schema/bootstrap.sh").read_text(), 320)
    assert "RESTPP authentication enabled" in bootstrap
    # Loading the two schema jobs before installing queries avoids recompilation
    # of already-installed queries during the additive change.
    schema = [
        ("base", ROOT / "graphrag/history_schema/ChatHistory.gsql", False),
        ("journal", ROOT / "graphrag/history_schema/add_operation.gsql", True),
    ]
    sources = [(name, ROOT / f"graphrag/history_schema/queries/{name}.gsql", True) for name in QUERIES[:4]]
    sources += [
        ("readback", ROOT / "graphrag/history_schema/readback.gsql", True),
        ("retention", ROOT / "graphrag/history_schema/queries/ch_retention.gsql", True),
    ]
    for name, path, history in [*schema, *sources]:
        target = f"/tmp/phase10b-{name}.gsql"
        shell(f"cat > {target} <<'GSQL'\n{path.read_text()}\nGSQL\n")
        listing = command(target, history=history)
        if name in {"base", "journal"}:
            assert (
                "schema change succeeded" in listing.lower()
                or "successfully" in listing.lower()
            ), name
        print("Loaded", name, flush=True)
    outcome = command("'INSTALL QUERY " + ", ".join(QUERIES) + "'", history=True)
    assert "100% (7/7)" in outcome
    provision_writer()


def provision_writer():
    outcome = shell(
        """set +x
set -eu
umask 077
pw="$(cat /tmp/phase2b-test-admin)"
writer="LocalAa9$(tr -d '-' </proc/sys/kernel/random/uuid)Z"
gsql -u tigergraph -p "$pw" "CREATE USER -u phase10b_writer -p $writer" >/dev/null
gsql -u tigergraph -p "$pw" "GRANT ROLE admin ON GRAPH ChatHistory TO phase10b_writer"
printf '%s\n' "$writer" > /tmp/phase10b-writer-password
"""
    )
    assert "Successfully granted" in outcome


def graph_writer():
    password = verify.inside(["cat", "/tmp/phase10b-writer-password"]).strip()
    return verify.accepted(
        "Private runtime token",
        *verify.request(
            "/gsql/v1/tokens",
            basic="phase10b_writer:" + password,
            payload={"lifetime": 7200},
        ),
    )["token"]


def validate():
    ensure_target()
    admin = "tigergraph:" + verify.inside(["cat", "/tmp/phase2b-test-admin"]).strip()
    listing = command("ls", history=True)
    schema = verify.accepted(
        "Schema catalog", *verify.request(verify.GSQL_SCHEMA, basic=admin)
    )["results"]
    (journal,) = [row for row in schema["VertexTypes"] if row["Name"] == "CH_Operation"]
    original = {
        **schema,
        "VertexTypes": [
            row for row in schema["VertexTypes"] if row["Name"] != "CH_Operation"
        ],
    }
    verify.schema_checks(original, listing)
    verified_attributes = sum(
        len(
            {x["AttributeName"] for x in row["Attributes"]}
            | {row["PrimaryId"]["AttributeName"]}
        )
        for row in original["VertexTypes"]
    )
    source = (ROOT / "graphrag/history_schema/add_operation.gsql").read_text()
    expected = dict(re.findall(r"(\w+) (STRING|UINT)", source))
    primary = journal["PrimaryId"]
    assert (
        primary["AttributeName"] == "operation_id"
        and primary["PrimaryIdAsAttribute"] is True
    )
    attrs = {
        x["AttributeName"]: x["AttributeType"]["Name"] for x in journal["Attributes"]
    }
    attrs[primary["AttributeName"]] = primary["AttributeType"]["Name"]
    assert attrs == expected and journal["IsLocal"]
    writer = graph_writer()
    nonexistent = str(uuid4())
    scope = {"principal_key": nonexistent, "graph_keys": []}
    requests = [
        scope,
        {**scope, "conversation_id": nonexistent},
        {**scope, "conversation_id": nonexistent},
        {**scope, "answer_message_id": nonexistent, "trace_allowed": True},
        {
            k: []
            for k in (
                "users",
                "conversations",
                "messages",
                "traces",
                "steps",
                "operations",
            )
        },
        {},
        {"policy": "expired", "grace_ms": 0, "batch_size": 4, "expected_ids": []},
    ]
    status = {}
    for name, body in zip(QUERIES, requests, strict=True):
        path = f"/restpp/query/ChatHistory/{name}"
        anonymous, _ = verify.request(path, payload=body)
        assert anonymous in (401, 403), (name, anonymous)
        (output,) = verify.accepted(
            name, *verify.request(path, bearer=writer, payload=body)
        )["results"]
        status[name] = {
            "anonymous_http": anonymous,
            "writer_http": 200,
            "result": output.get("status", "ok"),
        }
    assert [status[q]["result"] for q in QUERIES[:6]] == [
        "ok",
        "not_found",
        "not_found",
        "not_found",
        "ok",
        "ok",
    ]
    return {
        "instance_id": ensure_target()["Id"],
        "version": "4.2.2",
        "no_host_ports": True,
        "verified_vertex_types": sorted(row["Name"] for row in schema["VertexTypes"]),
        "forward_edge_types": len(schema["EdgeTypes"]),
        "verified_base_attributes": verified_attributes,
        "journal_attributes": len(attrs),
        "queries": status,
    }


if __name__ == "__main__":
    if "--verify-only" not in sys.argv:
        install()
    evidence = validate()
    (ROOT / "tests/history/e2e/installation.json").write_text(
        json.dumps(evidence, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(evidence, indent=2), flush=True)
