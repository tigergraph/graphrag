"""Run the existing regression suites on the Phase 10B image IDs."""

import json
import runpy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
HERE = ROOT / "tests/history/e2e"


def main():
    images = json.loads((HERE / "images.json").read_text())
    regression = runpy.run_path(str(ROOT / "tests/history/benchmarks/run_regression.py"))["run"]
    retention = runpy.run_path(str(ROOT / "tests/history/retention/run_validation.py"))
    migration = runpy.run_path(str(ROOT / "tests/history/migration/run_validation.py"))
    backend, frontend = images["image"], images["frontend_build"]

    def run_retention():
        retention["runner"]["run"](
            backend,
            frontend,
            phase="phase9b",
            prepare=retention["prepare"],
            result_name="../e2e/phase9b-regression.json",
        )

    def run_migration():
        migration["runner"]["run"](
            backend,
            frontend,
            phase="phase10a",
            prepare=migration["prepare"],
            scenarios=["tigergraph", "restart"],
            result_name="../e2e/phase10a-regression.json",
        )

    suites = {
        phase: lambda phase=phase: regression(
            phase, evidence_dir="../e2e", images=images
        )
        for phase in ("phase6", "phase7", "phase8")
    }
    suites.update({"phase9b": run_retention, "phase10a": run_migration})
    results = {}
    for phase, suite in suites.items():
        try:
            suite()
            results[phase] = "passed"
        except Exception as error:
            results[phase] = type(error).__name__
        (HERE / "regression-summary.json").write_text(
            json.dumps(results, indent=2) + "\n", encoding="utf-8"
        )
        print(phase, results[phase], flush=True)


if __name__ == "__main__":
    main()
