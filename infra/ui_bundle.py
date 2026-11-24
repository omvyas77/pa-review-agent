"""Build the console bundle without Docker: Streamlit for Linux arm64 plus the ``ui/`` code.

The console runs on AWS's stock Python image (``infra/stacks/ui.py``), which unzips this folder
at start. Like ``infra/bundle.py``, uv downloads the exact locked versions as manylinux aarch64
wheels for Python 3.12; nothing is compiled and no image is built.

    site/                  the ``ui`` dependency group from uv.lock (Streamlit, httpx, Plotly)
    ui/                    app.py, api_client.py, views.py, screens/
    ui/demo/cases/<id>/    request Bundle and label of each demo case (``views.DEMO_CASES``)
    ui/demo/resubmissions/ the prepared demo documents (``data/demo/*.json``)

The console's code never imports ``pa_agent``: it talks to the API over HTTP only.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path

from bundle import PLATFORM, PYTHON_VERSION, folder_mb, install_command
from stacks.common import REPO_ROOT

DEFAULT_UI_BUNDLE_DIR = REPO_ROOT / "build" / "ui_bundle"
UI_DIR = REPO_ROOT / "ui"
CASES_DIR = REPO_ROOT / "data" / "cases" / "generated"
DEMO_DOCS_DIR = REPO_ROOT / "data" / "demo"

Runner = Callable[[Sequence[str]], None]


def _run(command: Sequence[str]) -> None:
    subprocess.run(list(command), check=True, cwd=REPO_ROOT)


def export_ui_command(requirements: Path) -> list[str]:
    return [
        "uv",
        "export",
        "--quiet",
        "--frozen",
        "--no-default-groups",
        "--only-group",
        "ui",
        "--no-emit-project",
        "--no-hashes",
        "--no-header",
        "--no-annotate",
        "--output-file",
        str(requirements),
    ]


def demo_case_ids() -> list[str]:
    """The ids in ``ui/views.py``'s ``DEMO_CASES``, read as text (no import of the UI)."""
    source = (UI_DIR / "views.py").read_text(encoding="utf-8")
    block = source.split("DEMO_CASES = {", 1)[1].split("}", 1)[0]
    return re.findall(r'^\s*"([A-Z0-9a-z-]+)":', block, flags=re.MULTILINE)


def build_ui_bundle(out_dir: Path = DEFAULT_UI_BUNDLE_DIR, run: Runner = _run) -> Path:
    """Rebuild ``out_dir`` from scratch and return it."""
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)
    with tempfile.TemporaryDirectory() as tmp:
        requirements = Path(tmp) / "requirements.txt"
        run(export_ui_command(requirements))
        run(install_command(requirements, out_dir / "site"))
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "demo")
    shutil.copytree(UI_DIR, out_dir / "ui", ignore=ignore)
    for case_id in demo_case_ids():
        target = out_dir / "ui" / "demo" / "cases" / case_id
        target.mkdir(parents=True)
        for name in ("request_bundle.json", "label.json"):
            shutil.copy2(CASES_DIR / case_id / name, target / name)
    shutil.copytree(DEMO_DOCS_DIR, out_dir / "ui" / "demo" / "resubmissions")
    for cache in [p for p in out_dir.rglob("__pycache__") if p.is_dir()]:
        shutil.rmtree(cache)
    for path in out_dir.rglob("*"):
        path.chmod(0o755 if path.is_dir() else 0o644)
    return out_dir


if __name__ == "__main__":
    bundle = build_ui_bundle()
    print(f"{bundle}: {folder_mb(bundle):.0f} MB unzipped ({PLATFORM}, Python {PYTHON_VERSION})")
