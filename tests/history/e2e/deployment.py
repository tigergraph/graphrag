"""Start the isolated browser deployment and record running provenance and observations."""

import contextlib
import json
import os
import runpy
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from uuid import uuid4

import httpx
import browser_probe as browser
import install as history

ROOT = Path(__file__).resolve().parents[3]
HERE = ROOT / "tests/history/e2e"
runner = runpy.run_path(str(ROOT / "tests/history/chat/run_validation.py"))
live_config = runpy.run_path(str(ROOT / "tests/history/traces/run_validation.py"))["prepare"]
verify = history.verify
docker, mount = runner["docker"], runner["mount"]
AUTHORITY = runner["AUTHORITY"]
STORAGE = runner["PROXY"]
GRAPH = browser.GRAPH
KNOWLEDGE = "tg-phase2b-history"
NET = history.NET
KNOWLEDGE_NET = runner["NET"]
EDGE = "tg-phase10b-edge"
BACKEND = "tg-phase10b-backend"
FRONTEND = "tg-phase10b-frontend"
PROXY = "tg-phase10b-authorities"
FENCE = "tg-phase10b-ui-fence"
PRIVATE = "/run/phase5-private"
BOOK = "Sable Orchard Almanac"
ORIGINAL = (
    "tigergraph",
    "graphrag",
    "graphrag-ui",
    "chat-history",
    "graphrag-ecc",
    "nginx",
    "tgdev-graphrag",
    "tgdev-graphrag-ui",
    "tgdev-chat-history",
    "tgdev-graphrag-ecc",
    "tgdev-nginx",
)


@contextlib.contextmanager
def target(container):
    old = verify.CONTAINER
    verify.CONTAINER = container
    try:
        yield
    finally:
        verify.CONTAINER = old


def warehouse_admin():
    return verify.inside(["cat", "/tmp/phase2b-test-admin"]).strip()


def knowledge_fixture():
    with target(KNOWLEDGE):
        passwd = warehouse_admin()
        admin = "tigergraph:" + passwd
        path = "/gsql/v1/schema/graphs/" + GRAPH
        status, schema = verify.request(path, basic=admin)
        if schema.get("error") is not False:
            script = f"""CREATE GRAPH {GRAPH}()
USE GRAPH {GRAPH}
CREATE SCHEMA_CHANGE JOB phase10b_books FOR GRAPH {GRAPH} {{
  ADD VERTEX PhaseTenBook (PRIMARY_ID book_id STRING, book_title STRING) WITH primary_id_as_attribute="true";
}}
RUN SCHEMA_CHANGE JOB phase10b_books
"""
            setup(script)
        status, schema = verify.request(path, basic=admin)
        schema = verify.accepted("Dedicated knowledge graph", status, schema)["results"]
        assert [v["Name"] for v in schema["VertexTypes"]] == ["PhaseTenBook"]
        token = verify.token(admin)
        path = "/restpp/graph/" + GRAPH
        verify.accepted(
            "Seed synthetic book",
            *verify.request(
                path,
                bearer=token,
                payload={
                    "vertices": {
                        "PhaseTenBook": {"demo": {"book_title": {"value": BOOK}}}
                    },
                },
            ),
        )
        row = verify.accepted(
            "Read synthetic knowledge fixture",
            *verify.request(path + "/vertices/PhaseTenBook/demo", bearer=token),
        )["results"][0]
        assert row["attributes"]["book_title"] == BOOK
        accounts = {
            browser.OWNER: passwd,
            browser.OTHER: verify.inside(
                ["cat", f"/tmp/{browser.OTHER}-password"]
            ).strip(),
        }
        setup(f"GRANT ROLE queryreader ON GRAPH {GRAPH} TO {browser.OTHER}\n")
        return accounts


def setup(gsql):
    run = subprocess.run(
        ["docker", "exec", "-i", KNOWLEDGE, "bash", "-ic", "bash"],
        input=(
            "set -eu\ncat >/tmp/phase10b-knowledge.gsql <<'GSQL'\n"
            + gsql
            + 'GSQL\ngsql -u tigergraph -p "$(cat /tmp/phase2b-test-admin)" '
            "/tmp/phase10b-knowledge.gsql\n"
        ).encode(),
        capture_output=True,
        timeout=300,
    )
    if run.returncode:
        raise RuntimeError("Private knowledge fixture command failed")
    return run.stdout.decode(errors="replace")


def configure(proxy, private, accounts):
    runner["probe"]["certs"](proxy, private)
    stored_forward = "proxy_pass http://phase10b_store;"
    knowledge_forward = "proxy_pass http://phase10b_knowledge;"
    (proxy / "default.conf").write_text(
        f"""
upstream phase10b_store {{ server {history.TARGET}:14240; }}
upstream phase10b_knowledge {{ server {KNOWLEDGE}:14240; }}
server {{
    listen 8443 ssl;
    server_name {STORAGE};
    ssl_certificate /run/probe-tls/server.pem;
    ssl_certificate_key /run/probe-tls/server.key;
    access_log off;
    location ~ ^/restpp/(graph/ChatHistory|query/ChatHistory/ch_[a-z_]+)$ {{
        limit_except POST {{ deny all; }} {stored_forward}
    }}
    location / {{ return 404; }}
}}
server {{
    listen 8443 ssl;
    server_name {AUTHORITY};
    ssl_certificate /run/probe-tls/server.pem;
    ssl_certificate_key /run/probe-tls/server.key;
    access_log off;
    location ~ ^/gsql/v1/(statements|tokens|queries/interpret|schema/graphs(/{GRAPH})?|udt/tuples)$ {{
      {knowledge_forward}
    }}
    location /restpp/version {{ {knowledge_forward} }}
    location ~ ^/restpp/(requesttoken|graph/{GRAPH}/vertices/PhaseTenBook(/demo)?)$ {{
      {knowledge_forward}
    }}
    location ~ ^/graph/{GRAPH}/vertices/PhaseTenBook(/demo)?$ {{
      rewrite ^/(.*)$ /restpp/$1 break;
      {knowledge_forward}
    }}
    location / {{ return 404; }}
}}
""",
        encoding="ascii",
        newline="\n",
    )
    registry = {
        "authority_origin": f"https://{AUTHORITY}:8443",
        "realm_id": str(uuid4()),
        "accounts": [
            {
                "username": name,
                "principal_key": str(uuid4()),
                "generation_id": str(uuid4()),
                "active": True,
            }
            for name in accounts
        ],
        "graphs": [{"name": GRAPH, "incarnation_id": str(uuid4()), "active": True}],
    }
    (private / "identity.json").write_text(json.dumps(registry), encoding="ascii")
    (private / "test-users.json").write_text(json.dumps(accounts), encoding="ascii")
    (private / "digest").write_text(os.urandom(32).hex(), encoding="ascii")
    with target(history.TARGET):
        (private / "bearer").write_text(history.graph_writer(), encoding="ascii")
    runner["config"](private, "phase10b-no-legacy")
    config = json.loads((private / "server_config.json").read_text())
    # ECC is outside this chat-only test, so a version probe fails locally
    # without waiting for a DNS timeout on an absent Compose service.
    config["graphrag_config"]["ecc"] = "http://127.0.0.1:8001"
    config["db_config"].update(
        graphname=GRAPH, username=browser.OTHER, password=accounts[browser.OTHER]
    )
    (private / "server_config.json").write_text(json.dumps(config), encoding="utf-8")
    configured = live_config(private)
    (private / "phase5_probe.py").write_text(
        (ROOT / "tests/history/chat/route_probe.py")
        .read_text(encoding="utf-8")
        .replace("ChStageProbe", GRAPH),
        encoding="utf-8",
    )
    shutil.copyfile(ROOT / "tests/history/migration/route_probe.py", private / "migration_probe.py")
    (private / "capture.txt").write_text(str(int(time.time()) - 60), encoding="ascii")
    shutil.copyfile(HERE / "backend_probe.py", private / "backend.py")
    (proxy / "edge.conf").write_text(
        f"""
server {{
    listen 80;
    access_log off;
    location / {{ proxy_pass http://{FRONTEND}:3000; }}
    location ~ ^/ui/.*/chat$ {{
      proxy_pass http://{BACKEND}:8000;
      proxy_http_version 1.1;
      proxy_set_header Upgrade $http_upgrade;
      proxy_set_header Connection "upgrade";
      proxy_read_timeout 180s;
    }}
    location /ui/ {{ proxy_pass http://{BACKEND}:8000; proxy_read_timeout 180s; }}
}}
""",
        encoding="ascii",
        newline="\n",
    )
    # nginx includes the default configuration only. Keep the public edge
    # configuration outside the shared TLS config directory.
    edge = private / "edge.conf"
    (proxy / "edge.conf").replace(edge)
    return configured, registry, edge


def flags(private, *, live=False, deterministic=False, structural_fixture=False):
    values = {
        "PYTHONPATH": "/code",
        "PYTHONDONTWRITEBYTECODE": "1",
        "SERVER_CONFIG": f"{PRIVATE}/{'live_config.json' if live else 'server_config.json'}",
        "INIT_EMBED_STORE": "false",
        "HISTORY_BACKEND": "tigergraph",
        "HISTORY_TIGERGRAPH_URL": f"https://{STORAGE}:8443",
        "HISTORY_KNOWLEDGE_URL": f"https://{AUTHORITY}:8443",
        "HISTORY_BEARER_FILE": f"{PRIVATE}/bearer",
        "HISTORY_DIGEST_KEY_FILE": f"{PRIVATE}/digest",
        "HISTORY_IDENTITY_FILE": f"{PRIVATE}/identity.json",
        "HISTORY_STORAGE_CA_FILE": f"{PRIVATE}/ca.pem",
        "HISTORY_KNOWLEDGE_CA_FILE": f"{PRIVATE}/ca.pem",
        "HISTORY_WRITER_FENCE_FILE": "/run/history-fence/coordinator.lock",
        "PHASE10B_DETERMINISTIC": "1" if deterministic else "0",
        "PHASE10B_STRUCTURAL_FIXTURE": "1" if structural_fixture else "0",
    }
    return [
        *mount(private, PRIVATE),
        "--mount",
        f"type=volume,source={FENCE},target=/run/history-fence",
        *[
            item
            for key, value in values.items()
            for item in ("--env", f"{key}={value}")
        ],
    ]


def unique_image(name, expected):
    row = json.loads(docker("inspect", name, capture=True))[0]
    assert row["Image"] == expected["image_id"]
    assert (
        row["Config"]["Labels"]["graphrag.source.sha256"] == expected["source_sha256"]
    )
    return {
        "container_id": row["Id"],
        "image_id": row["Image"],
        "source_sha256": expected["source_sha256"],
    }


def fingerprint():
    return docker(
        "inspect", "-f", "{{.Id}} {{.State.StartedAt}}", *ORIGINAL, capture=True
    )


def await_edge():
    for _ in range(90):
        try:
            api = httpx.get(browser.URL + "/ui/phase10b-readiness", timeout=2)
            ui = httpx.get(browser.URL + "/", timeout=2)
            if (
                api.status_code == 404
                and api.headers.get("content-type", "").startswith("application/json")
                and ui.status_code == 200
            ):
                return
        except httpx.HTTPError:
            pass
        time.sleep(1)
    raise RuntimeError("Browser edge startup timed out")


def check_live(accounts):
    prompt = (
        "Use structural retrieval to look up the book title of the PhaseTenBook vertex "
        "with primary ID demo. Return the exact book title from TigerGraph."
    )
    try:
        with httpx.Client(
            base_url=browser.URL,
            auth=(browser.OWNER, accounts[browser.OWNER]),
            timeout=120,
        ) as client:
            request = client.get(
                f"/ui/{GRAPH}/query",
                params={
                    "q": prompt,
                    "mode": "agentic",
                    "rag_pattern": "reactive",
                    "include_fields": "all",
                },
            )
            witness = json.loads(request.json()) if request.status_code == 200 else {}
            trace = (
                client.get("/ui/trace/" + witness["message_id"])
                if witness.get("message_id")
                else None
            )
            trace_data = trace.json() if trace and trace.status_code == 200 else {}
        steps = trace_data.get("query_sources", {}).get("agent_steps", [])
        tool_steps = [
            s
            for s in steps
            if s["node"] == "tool"
            and (s["output"] or {}).get("tool") == "graphrag__structural_retrieve"
        ]
        return {
            "application_http": request.status_code,
            "response_matched_graph_title": BOOK in witness.get("content", ""),
            "trace_http": trace.status_code if trace is not None else None,
            "step_names": [s["node"] for s in steps],
            "tool_calls": [
                {
                    "tool": (s["output"] or {}).get("tool"),
                    "ok": (s["output"] or {}).get("ok"),
                    "note": str((s["output"] or {}).get("note", ""))[:160],
                }
                for s in steps
                if s["node"] == "tool"
            ],
            "structural_tool_recorded": bool(tool_steps),
            "structural_tool_succeeded": any(
                (s["output"] or {}).get("ok") is True for s in tool_steps
            ),
            "terminal_status": trace_data.get("query_sources", {}).get("trace_status"),
        }
    except (ValueError, KeyError, httpx.HTTPError) as error:
        return {"error": type(error).__name__}


def main():
    images = json.loads((HERE / "images.json").read_text())
    before = fingerprint()
    accounts = knowledge_fixture()
    evidence = {
        "knowledge_fixture_created_and_read": True,
        "knowledge_fixture_book": BOOK,
        "knowledge_instance_id": docker(
            "inspect", "-f", "{{.Id}}", KNOWLEDGE, capture=True
        ).strip(),
        "history_instance_id": history.ensure_target()["Id"],
    }
    assert evidence["knowledge_instance_id"] != evidence["history_instance_id"]
    launched = []
    with tempfile.TemporaryDirectory(prefix="graphrag-phase10b-ui-") as folder:
        proxy, private = Path(folder) / "proxy", Path(folder) / "private"
        proxy.mkdir()
        private.mkdir()
        configured, registry, edge_file = configure(proxy, private, accounts)
        docker("volume", "create", "--label", "graphrag.phase=10b", FENCE, capture=True)

        def launch(name, image, extra=(), args=()):
            docker(
                "run",
                "--detach",
                "--name",
                name,
                "--pull",
                "never",
                "--network",
                NET,
                "--label",
                "graphrag.phase=10b",
                *extra,
                image,
                *args,
                capture=True,
            )
            launched.append(name)

        def backend(*, use_provider=False, structural_fixture=False):
            launch(
                BACKEND,
                images["image"]["image_id"],
                [
                    "--entrypoint",
                    "python",
                    *flags(
                        private,
                        live=use_provider,
                        deterministic=not use_provider,
                        structural_fixture=structural_fixture,
                    ),
                ],
                ["-u", PRIVATE + "/backend.py"],
            )
            return unique_image(BACKEND, images["image"])

        def stop_backend():
            docker("stop", "-t", "30", BACKEND, capture=True)
            docker("rm", BACKEND, capture=True)
            launched.remove(BACKEND)

        try:
            # A separate TLS proxy is the only member added to the prior
            # private development database network for the browser scenario.
            launch(
                PROXY,
                "nginx",
                [
                    "--network",
                    KNOWLEDGE_NET,
                    "--network-alias",
                    STORAGE,
                    "--network-alias",
                    AUTHORITY,
                    *mount(proxy / "default.conf", "/etc/nginx/conf.d/default.conf"),
                    *mount(proxy, "/run/probe-tls"),
                ],
            )
            output = docker(
                "run",
                "--rm",
                "--pull",
                "never",
                "--network",
                NET,
                "--entrypoint",
                "python",
                *flags(private),
                images["image"]["image_id"],
                "-u",
                PRIVATE + "/backend.py",
                "migrate",
                capture=True,
            )
            (imported,) = [
                json.loads(line.split(" ", 1)[1])
                for line in output.splitlines()
                if line.startswith("PHASE10B_IMPORT ")
            ]
            evidence["migration"] = imported["counts"]
            evidence["frontend"] = None
            launch(
                FRONTEND,
                images["frontend_build"]["image_id"],
                extra=["--network-alias", "graphrag-ui"],
                args=["serve", "-s", "dist", "-l", "3000"],
            )
            evidence["frontend"] = unique_image(FRONTEND, images["frontend_build"])
            evidence["backend"] = backend(use_provider=configured)
            launch(
                EDGE,
                "nginx",
                [
                    "-p",
                    "127.0.0.1:18110:80",
                    *mount(edge_file, "/etc/nginx/conf.d/default.conf"),
                ],
            )
            await_edge()
            if configured:
                evidence["live_unmodified"] = check_live(accounts)
                save(evidence)
                stop_backend()
                if not evidence["live_unmodified"].get("structural_tool_succeeded"):
                    backend(use_provider=True, structural_fixture=True)
                    docker("restart", EDGE, capture=True)
                    await_edge()
                    evidence["live_with_api_reference_fixture"] = check_live(accounts)
                    save(evidence)
                    stop_backend()
                evidence["backend"] = backend()
                docker("restart", EDGE, capture=True)
                await_edge()
            else:
                evidence["live_unmodified"] = {
                    "blocker": "configured provider unavailable"
                }
            save(evidence)

            def restart():
                docker("restart", "-t", "30", BACKEND, capture=True)
                await_edge()
                evidence["backend_after_restart"] = unique_image(
                    BACKEND, images["image"]
                )

            evidence["browser"] = browser.exercise(
                accounts, imported["receipt"], restart
            )
            browser_result = evidence["browser"]
            with target(history.TARGET):
                writer = (private / "bearer").read_text()
                ids = [browser_result[label] for label in ("room_a", "room_b")]
                messages = [browser_result[label] for label in ("answer_a", "answer_b")]
                (rows,) = verify.accepted(
                    "Independent browser write verification",
                    *verify.request(
                        "/restpp/query/ChatHistory/ch_write_snapshot",
                        bearer=writer,
                        payload={
                            "users": [],
                            "conversations": ids,
                            "messages": messages,
                            "traces": [],
                            "steps": [],
                            "operations": [],
                        },
                    ),
                )["results"]
                owners = {
                    row["v_id"]: row["attributes"]["owner_key"]
                    for row in rows["conversations"]
                }
                account_ids = [
                    record["principal_key"] for record in registry["accounts"]
                ]
                assert owners == dict(zip(ids, account_ids))
                assert {r["v_id"] for r in rows["messages"]} == set(messages)
                turns = {
                    message["v_id"]: message["attributes"]["turn_key"]
                    for message in rows["messages"]
                }
                (trace_rows,) = verify.accepted(
                    "Independent trace verification",
                    *verify.request(
                        "/restpp/query/ChatHistory/ch_write_snapshot",
                        bearer=writer,
                        payload={
                            "users": [],
                            "conversations": [],
                            "messages": [],
                            "traces": list(turns.values()),
                            "steps": [],
                            "operations": [],
                        },
                    ),
                )["results"]
                by_id = {row["v_id"]: row["attributes"] for row in trace_rows["traces"]}
                assert all(
                    by_id[turn]["answer_message_id"] == answer
                    and by_id[turn]["trace_state"] == "SUCCEEDED"
                    and by_id[turn]["kept_steps"] > 0
                    for answer, turn in turns.items()
                )
                evidence["independent_database_owner_and_message_verification"] = True
                evidence["independent_trace_verification_for_both_owners"] = True
            legacy_count = docker(
                "exec",
                BACKEND,
                "sh",
                "-c",
                "if [ -d /code/trace_logs ]; then find /code/trace_logs -name '*.json'; fi",
                capture=True,
            )
            assert not legacy_count.strip()
            evidence["legacy_trace_files_created"] = 0
        finally:
            for name in reversed(launched):
                docker("stop", "-t", "30", name, capture=True)
                docker("rm", name, capture=True)
            docker("volume", "rm", FENCE, capture=True)
            setup(f"REVOKE ROLE queryreader ON GRAPH {GRAPH} FROM {browser.OTHER}\n")
            evidence["original_container_fingerprint_unchanged"] = (
                fingerprint() == before
            )
            save(evidence)


def save(evidence):
    (HERE / "browser-results.json").write_text(
        json.dumps(evidence, indent=2) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
