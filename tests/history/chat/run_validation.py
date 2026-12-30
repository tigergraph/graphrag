"""Build the working tree and exercise the isolated Phase 5 application."""

import hashlib
import json
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[3]
sys.dont_write_bytecode = True
probe = runpy.run_path(str(ROOT / "tests/history/service/run_probe.py"))
PHASE_DIRS = {
    "phase5": "tests/history/chat",
    "phase6": "tests/history/traces",
    "phase7": "tests/history/auth",
    "phase8": "tests/history/agent_isolation",
    "phase9a": "tests/history/benchmarks",
    "phase9b": "tests/history/retention",
    "phase10a": "tests/history/migration",
    "phase10b": "tests/history/e2e",
}
docker, mount = probe["docker"], probe["mount"]
NET, PROXY, AUTHORITY = (probe[name] for name in ("NET", "PROXY", "AUTHORITY"))
PRIVATE = "/run/phase5-private"


def git(*args):
    return subprocess.check_output(["git", "-C", str(ROOT), *args])


def package_files(context, files):
    manifest = hashlib.sha256()
    for name in sorted(files):
        raw = (ROOT / name).read_bytes()
        manifest.update(name.encode() + b"\0" + hashlib.sha256(raw).digest())
        target = context / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
    return manifest.hexdigest()


def build(context, phase="phase5"):
    base = docker("inspect", "-f", "{{.Image}}", "tgdev-graphrag", capture=True).strip()
    base_tag = docker("inspect", "-f", "{{.Config.Image}}", "tgdev-graphrag", capture=True).strip()
    assert base_tag.startswith("graphrag-fork/graphrag:dev-")
    assert base == docker("image", "inspect", "-f", "{{.Id}}", base_tag, capture=True).strip()
    revision = git("rev-parse", "HEAD").decode().strip()
    base_revision = base_tag.split(":dev-", 1)[1].split("-")[0]
    requirements = (ROOT / "common/requirements.txt").read_bytes().replace(b"\r\n", b"\n")
    assert git("show", f"{base_revision}:common/requirements.txt").replace(b"\r\n", b"\n") == requirements
    files = set(filter(None, git("ls-files", "-z", "graphrag/app", "common", "VERSION").decode().split("\0")))
    files.difference_update({"graphrag/app/common", "graphrag/app/configs"})
    files.update(path.relative_to(ROOT).as_posix() for path in (ROOT / "graphrag/app/history").glob("*.py"))
    files.add("graphrag/app/agent/history_reader.py")
    digest = package_files(context, files)
    tag = f"graphrag-fork/graphrag:{phase}-{revision[:12]}-{digest[:12]}"
    shutil.copyfile(ROOT / "tests/history/chat/Dockerfile", context / "Dockerfile")
    docker("build", "--pull=false", "--build-arg", f"PHASE5_BASE={base_tag}",
           "--label", f"org.opencontainers.image.revision={revision}",
           "--label", f"graphrag.source.sha256={digest}", "-t", tag, str(context))
    image_id = docker("image", "inspect", "-f", "{{.Id}}", tag, capture=True).strip()
    return {"tag": tag, "image_id": image_id, "base_image_id": base,
            "git_head": revision, "source_sha256": digest}


def build_ui(context, revision, phase="phase5"):
    base = docker("inspect", "-f", "{{.Config.Image}}", "tgdev-graphrag-ui", capture=True).strip()
    assert base.startswith("graphrag-fork/graphrag-ui:dev-")
    base_revision = base.split(":dev-", 1)[1].split("-")[0]
    for name in ("graphrag-ui/package.json", "graphrag-ui/pnpm-lock.yaml"):
        assert git("show", f"{base_revision}:{name}").replace(b"\r\n", b"\n") == (
            ROOT / name).read_bytes().replace(b"\r\n", b"\n")
    files = list(filter(None, git("ls-files", "-z", "graphrag-ui").decode().split("\0")))
    digest = package_files(context, files)
    tag = f"graphrag-fork/graphrag-ui:{phase}-{revision[:12]}-{digest[:12]}"
    docker("build", "--pull=false", "--build-arg", f"PHASE5_UI_BASE={base}", "-f",
           str(ROOT / "tests/history/chat/Dockerfile.ui"), "--label", f"org.opencontainers.image.revision={revision}",
           "--label", f"graphrag.source.sha256={digest}", "-t", tag, str(context))
    return {"tag": tag, "image_id": docker("image", "inspect", "-f", "{{.Id}}", tag, capture=True).strip(),
            "source_sha256": digest}


def config(private, legacy):
    settings = json.loads((ROOT / "docs/tutorials/configs/server_config.json").read_text())
    settings["db_config"].update(hostname=f"https://{AUTHORITY}", gsPort="8443", restppPort="8443")
    settings["graphrag_config"]["chat_history_api"] = f"http://{legacy}:8002"
    settings["chat_config"].update(dbPath="/data/chats.db", dbLogPath="/data/db.log")
    (private / "server_config.json").write_text(json.dumps(settings), encoding="utf-8")


def run(image, frontend, *, phase="phase5", prepare=None, scenarios=None,
        result_name="results.json", container_resources=None):
    network = json.loads(docker("network", "inspect", NET, capture=True))[0]
    assert {entry["Name"] for entry in network["Containers"].values()} == {"tg-phase2b-history"}
    original = ("tigergraph", "graphrag", "chat-history", "tgdev-graphrag", "tgdev-chat-history")
    fingerprint = lambda: docker("inspect", "-f", "{{.Id}} {{.State.StartedAt}}", *original, capture=True)
    old_containers = fingerprint()
    suffix = uuid4().hex[:10]
    legacy = f"tg-{phase}-sqlite-" + suffix
    fence = f"tg-{phase}-fence-" + suffix
    legacy_image = docker("inspect", "-f", "{{.Config.Image}}", "tgdev-chat-history", capture=True).strip()
    assert legacy_image.startswith("graphrag-fork/chat-history:dev-")
    with tempfile.TemporaryDirectory(prefix=f"graphrag-{phase}-private-") as folder:
        proxy, private = Path(folder) / "proxy", Path(folder) / "private"
        proxy.mkdir()
        private.mkdir()
        probe["provision_files"](proxy, private)
        proxy_conf = proxy / "default.conf"
        proxy_conf.write_text(proxy_conf.read_text().replace(
            "schema/graphs/[A-Za-z_][A-Za-z0-9_]*", "schema/graphs(/[A-Za-z_][A-Za-z0-9_]*)?"
        ).replace(
            "location ~ ^/gsql", "location = /restpp/version { proxy_pass http://phase4_graph; }\n    location ~ ^/gsql"
        ), encoding="utf-8", newline="\n")
        config(private, legacy)
        live_config = bool(prepare(private)) if prepare else False
        launched = []
        docker("volume", "create", "--label", f"graphrag.{phase}=validation", fence, capture=True)
        try:
            docker("run", "--detach", "--rm", "--pull", "never", "--name", PROXY, "--network", NET,
                   "--network-alias", AUTHORITY, *mount(proxy, "/run/probe-tls"),
                   *mount(proxy_conf, "/etc/nginx/conf.d/default.conf"), "nginx", capture=True)
            launched.append(PROXY)
            docker("run", "--detach", "--rm", "--pull", "never", "--name", legacy, "--network", NET,
                   "--tmpfs", "/data", "--env", "CONFIG_FILES=/configs/server_config.json",
                   *mount(private / "server_config.json", "/configs/server_config.json"),
                   legacy_image, capture=True)
            launched.append(legacy)

            def sqlite_digest():
                return docker("exec", legacy, "sha256sum", "/data/chats.db", capture=True).split()[0]

            for _ in range(30):
                if subprocess.run(["docker", "exec", legacy, "test", "-s", "/data/chats.db"],
                                  capture_output=True).returncode == 0:
                    break
                time.sleep(0.5)
            initial_sqlite = sqlite_digest()
            outcomes = {}
            env = {
                "PYTHONPATH": "/code", "PYTHONDONTWRITEBYTECODE": "1",
                "SERVER_CONFIG": f"{PRIVATE}/server_config.json", "INIT_EMBED_STORE": "false",
                "HISTORY_TIGERGRAPH_URL": f"https://{PROXY}:8443",
                "HISTORY_KNOWLEDGE_URL": f"https://{AUTHORITY}:8443",
                "HISTORY_BEARER_FILE": f"{PRIVATE}/bearer",
                "HISTORY_DIGEST_KEY_FILE": f"{PRIVATE}/digest",
                "HISTORY_IDENTITY_FILE": f"{PRIVATE}/identity.json",
                "HISTORY_STORAGE_CA_FILE": f"{PRIVATE}/ca.pem",
                "HISTORY_KNOWLEDGE_CA_FILE": f"{PRIVATE}/ca.pem",
                "HISTORY_WRITER_FENCE_FILE": "/run/history-fence/coordinator.lock",
            }
            flags = [part for key, value in env.items() for part in ("--env", f"{key}={value}")]
            if scenarios is None:
                scenarios = ["tigergraph", "restart"] + (["live"] if live_config else []) + ["legacy"]
            for scenario in scenarios:
                name = f"tg-{phase}-{scenario}-{suffix}"
                scenario_flags = (["--env", f"SERVER_CONFIG={PRIVATE}/live_config.json"]
                                  if scenario == "live" else [])
                out = docker("run", "--rm", "--pull", "never", "--name", name, "--network", NET,
                             "--entrypoint", "python", *flags, *scenario_flags,
                             "--env", f"HISTORY_BACKEND={'legacy' if scenario == 'legacy' else 'tigergraph'}",
                             *mount(private, PRIVATE), *mount(ROOT / PHASE_DIRS[phase] / "route_probe.py", "/phase-probe.py"),
                             "--mount", f"type=volume,source={fence},target=/run/history-fence",
                             image["image_id"], "-u", "/phase-probe.py", scenario, capture=True)
                result, = [line.removeprefix("PHASE5_RESULT ") for line in out.splitlines()
                           if line.startswith("PHASE5_RESULT ")]
                outcomes[scenario] = json.loads(result)
                if scenario == "tigergraph":
                    (private / "receipt.json").write_text(json.dumps(outcomes[scenario]["receipt"]))
                    # The probe witnesses the intercepted response after the
                    # actual database request returned, and the writer has
                    # exited. It is now safe to admit the replacement.
                    docker("run", "--rm", "--pull", "never", "--network", "none",
                           "--entrypoint", "python",
                           "--mount", f"type=volume,source={fence},target=/run/history-fence",
                           image["image_id"], "-m", "history.fence", "--confirm-drained",
                           "/run/history-fence/coordinator.lock", capture=True)
                if scenario != "legacy":
                    assert sqlite_digest() == initial_sqlite, "TigerGraph operation modified legacy SQLite"
            legacy_changed = sqlite_digest() != initial_sqlite
            assert legacy_changed == ("legacy" in outcomes)
            assert fingerprint() == old_containers
            evidence = {"image": image, "frontend_build": frontend, "scenarios": outcomes,
                        "tigergraph_sqlite_unchanged": True,
                        "legacy_sqlite_changed": legacy_changed, "existing_container_ids_and_start_times_unchanged": True}
            if container_resources is not None:
                evidence["container_resources"] = container_resources()
            (ROOT / PHASE_DIRS[phase] / result_name).write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
            print(json.dumps(evidence, indent=2))
        finally:
            for name in reversed(launched):
                docker("stop", name, capture=True)
            docker("volume", "rm", fence, capture=True)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="graphrag-phase5-build-") as folder:
        built = build(Path(folder) / "backend")
        frontend = build_ui(Path(folder) / "frontend", built["git_head"])
    print(json.dumps(built), flush=True)
    if "--build-only" not in sys.argv:
        run(built, frontend)
