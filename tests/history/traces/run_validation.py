"""Build the Phase 6 snapshot and validate it on the disposable history instance."""

import json
import runpy
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
phase5 = runpy.run_path(str(ROOT / "tests/history/chat/run_validation.py"))


def prepare(private):
    local = ROOT / "tests/history/dev_stack/runtime/configs/server_config.json"
    if not local.is_file():
        return False
    llm = json.loads(local.read_text(encoding="utf-8-sig")).get("llm_config", {})
    auth = llm.get("authentication_configuration", {})
    key = auth.get("GOOGLE_API_KEY")
    if not key or key.startswith("YOUR_"):
        return False
    path = private / "live_config.json"
    config = json.loads((private / "server_config.json").read_text())
    config["llm_config"] = {**llm, "authentication_configuration": {"GOOGLE_API_KEY": key}}
    path.write_text(json.dumps(config), encoding="utf-8")
    return True


def install():
    docker = phase5["docker"]
    network = json.loads(docker("network", "inspect", phase5["NET"], capture=True))[0]
    assert {entry["Name"] for entry in network["Containers"].values()} == {"tg-phase2b-history"}
    query = (ROOT / "graphrag/history_schema/queries/ch_get_trace.gsql").read_text()
    shell = """set -e
cat > /tmp/phase6-ch_get_trace.gsql <<'GSQL'
""" + query + """
GSQL
gsql -u tigergraph -p "$(cat /tmp/phase2b-test-admin)" -g ChatHistory /tmp/phase6-ch_get_trace.gsql
gsql -u tigergraph -p "$(cat /tmp/phase2b-test-admin)" -g ChatHistory 'INSTALL QUERY ch_get_trace'
"""
    result = subprocess.run(["docker", "exec", "-i", "tg-phase2b-history", "bash", "-ic", "bash"],
                            input=shell.encode(), capture_output=True, timeout=300, check=True)
    output = result.stdout.decode()
    if "[by_question=VALUE]" not in output or "100% (1/1)" not in output:
        raise RuntimeError(output)
    print("Installed private ch_get_trace")


if __name__ == "__main__":
    if "--install" in sys.argv:
        install()
    with tempfile.TemporaryDirectory(prefix="graphrag-phase6-build-") as folder:
        image = phase5["build"](Path(folder) / "backend", "phase6")
        ui = phase5["build_ui"](Path(folder) / "frontend", image["git_head"], "phase6")
    print(json.dumps({"image": image, "frontend": ui}), flush=True)
    if "--build-only" not in sys.argv:
        phase5["run"](image, ui, phase="phase6", prepare=prepare)
