"""Run reliability and retention fixtures with the latest isolated fork image."""
import json
import runpy
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
runner = runpy.run_path(str(ROOT / "tests/history/chat/run_validation.py"))


def install():
    docker = runner["docker"]
    network = json.loads(docker("network", "inspect", runner["NET"], capture=True))[0]
    assert {node["Name"] for node in network["Containers"].values()} == {"tg-phase2b-history"}
    settings = docker("inspect", "-f", "{{json .HostConfig.PortBindings}}", "tg-phase2b-history", capture=True)
    assert not json.loads(settings)
    source = (ROOT / "graphrag/history_schema/queries/ch_retention.gsql").read_text()
    script = """set -e
cat > /tmp/phase9b-ch_retention.gsql <<'GSQL'
""" + source + """
GSQL
gsql -u tigergraph -p "$(cat /tmp/phase2b-test-admin)" -g ChatHistory /tmp/phase9b-ch_retention.gsql
gsql -u tigergraph -p "$(cat /tmp/phase2b-test-admin)" -g ChatHistory 'INSTALL QUERY ch_retention'
"""
    out = subprocess.run(["docker", "exec", "-i", "tg-phase2b-history", "bash", "-ic", "bash"],
                         input=script.encode(), capture_output=True, timeout=350, check=False)
    compiled = out.stdout.decode()
    if out.returncode or "apply_batch" not in compiled or "100% (1/1)" not in compiled:
        raise RuntimeError(compiled)
    print("Installed private retention query", flush=True)


def prepare(private):
    shutil.copyfile(ROOT / "tests/history/chat/route_probe.py", private / "phase5_probe.py")
    return False


if __name__ == "__main__":
    if "--install" in sys.argv or "--install-only" in sys.argv:
        install()
    if "--regressions" in sys.argv:
        result = json.loads((ROOT / "tests/history/retention/results.json").read_text())
        regression = runpy.run_path(str(ROOT / "tests/history/benchmarks/run_regression.py"))["run"]
        for phase in ("phase6", "phase7", "phase8"):
            regression(phase, evidence_dir="../retention", images=result)
    elif "--install-only" not in sys.argv:
        with tempfile.TemporaryDirectory(prefix="graphrag-phase9b-build-") as folder:
            image = runner["build"](Path(folder) / "backend", "phase9b")
        frontend = json.loads((ROOT / "tests/history/benchmarks/after.json").read_text())["frontend_build"]
        runner["run"](image, frontend, phase="phase9b", prepare=prepare)
