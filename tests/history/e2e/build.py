"""Build current fork images and record exact source and image identifiers."""

import json
import runpy
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
runner = runpy.run_path(str(ROOT / "tests/history/chat/run_validation.py"))

if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="graphrag-phase10b-build-") as folder:
        path = Path(folder)
        backend = runner["build"](path / "backend", "phase10b")
        frontend = runner["build_ui"](
            path / "frontend", backend["git_head"], "phase10b"
        )
    (ROOT / "tests/history/e2e/images.json").write_text(
        json.dumps({"image": backend, "frontend_build": frontend}, indent=2) + "\n",
        encoding="utf-8",
    )
