"""Run concurrency experiments using the immutable Phase 9A image."""
import json
import runpy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
runner = runpy.run_path(str(ROOT / "tests/history/chat/run_validation.py"))


if __name__ == "__main__":
    record = json.loads((ROOT / "tests/history/benchmarks/after.json").read_text())
    runner["run"](record["image"], record["frontend_build"], phase="phase9a1",
                  scenarios=["tigergraph", "restart"])
