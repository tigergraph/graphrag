"""Run existing routed regressions against the exact optimized benchmark image."""
import json
from pathlib import Path
import runpy
import sys

ROOT = Path(__file__).resolve().parents[3]
phase7 = runpy.run_path(str(ROOT / "tests/history/auth/run_validation.py"))
phase8 = runpy.run_path(str(ROOT / "tests/history/agent_isolation/run_validation.py"))
runner = phase7["runner"]


def run(phase, *, evidence_dir=None, images=None):
    if evidence_dir is None:
        evidence_dir = "../benchmarks"
    if images is None:
        images = json.loads((ROOT / "tests/history/benchmarks/after.json").read_text())
    image, frontend = images["image"], images["frontend_build"]
    if phase == "phase6":
        runner["run"](image, frontend, phase=phase, prepare=None, result_name=f"{evidence_dir}/phase6-regression.json")
    if phase == "phase7":
        with phase7["graph_admin"]() as account:
            phase7["prepare"].__globals__["account"] = account
            runner["run"](image, frontend, phase=phase, prepare=phase7["prepare"],
                          result_name=f"{evidence_dir}/phase7-regression.json")
    if phase == "phase8":
        phase8["provision"]()
        def offline(private):
            sys.argv.append("--offline")
            try:
                (private / "phase9a-exact-prompt").touch()
                return phase8["prepare"](private)
            finally:
                sys.argv.pop()
        with phase8["readers"]():
            runner["run"](image, frontend, phase=phase, prepare=offline,
                          result_name=f"{evidence_dir}/phase8-regression.json")


if __name__ == "__main__":
    phases = ("phase6", "phase7", "phase8") if sys.argv[1:] == ["all"] else sys.argv[1:]
    for phase in phases:
        run(phase)
        print(f"{phase} regression complete", flush=True)
