"""Build the fork and validate migration using only private synthetic records."""

import json
import runpy
import shutil
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
runner = runpy.run_path(str(ROOT / "tests/history/chat/run_validation.py"))


def prepare(private):
    shutil.copyfile(ROOT / "tests/history/chat/route_probe.py", private / "phase5_probe.py")
    (private / "capture.txt").write_text(str(int(time.time()) - 60), encoding="ascii")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="graphrag-phase10a-build-") as folder:
        image = runner["build"](Path(folder) / "backend", "phase10a")
    frontend = json.loads((ROOT / "tests/history/retention/results.json").read_text())["frontend_build"]
    runner["run"](
        image,
        frontend,
        phase="phase10a",
        prepare=prepare,
        scenarios=["tigergraph", "restart"],
    )
