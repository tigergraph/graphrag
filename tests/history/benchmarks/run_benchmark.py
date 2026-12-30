"""Build and measure an isolated backend on the private development fixture."""
import argparse
import json
import runpy
import shutil
import subprocess
import tempfile
from pathlib import Path
from threading import Event, Thread

ROOT = Path(__file__).resolve().parents[3]
runner = runpy.run_path(str(ROOT / "tests/history/chat/run_validation.py"))


def monitor(stop, samples):
    while not stop.is_set():
        try:
            raw = subprocess.check_output(["docker", "stats", "--no-stream", "--format",
                                           "{{json .}}"], timeout=12, text=True)
            for line in raw.splitlines():
                row = json.loads(line)
                if row["Name"] == "tg-phase2b-history" or row["Name"].startswith("tg-phase9a-tigergraph-"):
                    samples.append({key: row[key] for key in ("Name", "CPUPerc", "MemUsage", "MemPerc", "NetIO", "BlockIO")})
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        stop.wait(5)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("variant", choices=["before","after"])
    parser.add_argument("--install-list-query", action="store_true")
    parser.add_argument("--preview-only", action="store_true")
    parser.add_argument("--rooms", type=int, default=10000)
    parser.add_argument("--image", help="Reuse an immutable previously built image for the selected variant")
    args = parser.parse_args()
    if args.install_list_query:
        net = json.loads(runner["docker"]("network", "inspect", runner["NET"], capture=True))[0]
        assert {item["Name"] for item in net["Containers"].values()} == {"tg-phase2b-history"}
        source = (ROOT / "graphrag/history_schema/queries/ch_list_conversations.gsql").read_text()
        script = """set -e
cat > /tmp/phase9a-list.gsql <<'GSQL'
""" + source + """
GSQL
gsql -u tigergraph -p "$(cat /tmp/phase2b-test-admin)" -g ChatHistory /tmp/phase9a-list.gsql
gsql -u tigergraph -p "$(cat /tmp/phase2b-test-admin)" -g ChatHistory 'INSTALL QUERY ch_list_conversations'
"""
        proc = subprocess.run(["docker", "exec", "-i", "tg-phase2b-history", "bash", "-ic", "bash"],
                              input=script.encode(), capture_output=True, check=True, timeout=300)
        output = proc.stdout.decode()
        if "ch_list_conversations" not in output or "100% (1/1)" not in output:
            raise RuntimeError(output)
        print("Installed standard list query", flush=True)
    phase8 = json.loads((ROOT / "tests/history/agent_isolation/results.json").read_text())
    if args.image:
        assert args.image == phase8["image"]["image_id"] and args.variant == "before"
        image = phase8["image"]
    else:
        with tempfile.TemporaryDirectory(prefix="phase9a-build-") as directory:
            image = runner["build"](Path(directory) / "backend", "phase9a-" + args.variant)
    def prepare(private):
        shutil.copyfile(ROOT / "tests/history/chat/route_probe.py", private / "phase5_probe.py")
        (private / "size").write_text(str(args.rooms))
        (private / "variant").write_text(args.variant)
        if args.preview_only:
            (private / "preview-only").touch()
        return False
    stop, samples = Event(), []
    sampler = Thread(target=monitor,args=(stop,samples),daemon=True)
    sampler.start()
    try:
        runner["run"](image, phase8["frontend_build"], phase="phase9a", prepare=prepare,
                      scenarios=["tigergraph"], result_name=args.variant + ("-previews.json" if args.preview_only else ".json"),
                      container_resources=lambda: list(samples))
    finally:
        stop.set()
        sampler.join(15)


if __name__ == "__main__":
    main()
