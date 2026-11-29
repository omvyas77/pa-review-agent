"""Build the deployment bundle without Docker: one folder for the agent and both tool Lambdas.

AgentCore Runtime's direct code deployment and Lambda both take a zip of code plus its Linux
libraries. uv can install wheels for another platform, so the Linux arm64 libraries are
downloaded on any laptop; nothing is compiled and no container is built or pushed. CDK zips the
folder and uploads it to S3 with the rest of the file assets.

1. ``uv export``: the runtime dependencies pinned in ``uv.lock`` (no dependency groups), minus
   ``pyarrow``, which only the warehouse build uses (``pa_agent.data.tables`` loads it lazily).
2. ``uv pip install --target``: those exact versions as manylinux aarch64 wheels for Python
   3.12, binary wheels only (``--only-binary :all:``), nothing re-resolved (``--no-deps``).
3. Copy ``src/pa_agent``, ``config/`` and ``data/policies/``, and ``bundle_main.py`` as
   ``main.py``; drop ``__pycache__`` folders.
4. Write ``metrics_latest.json``: the headline numbers of the committed eval runs, which the
   API serves at ``GET /metrics/latest`` (the deployed API can't read ``results/``).

The same folder serves the agent and both Lambdas, so CDK uploads it once. Its size is checked
against Lambda's 250 MB unzipped limit (AgentCore allows 750 MB).
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path

from pa_agent.api.metrics import latest_metrics
from stacks.common import REPO_ROOT

DEFAULT_BUNDLE_DIR = REPO_ROOT / "build" / "bundle"
# AgentCore Runtime and the Lambda Python 3.12 runtime both run Amazon Linux 2023 on arm64
# (glibc 2.34), so manylinux_2_28 aarch64 wheels run on both.
PLATFORM = "aarch64-manylinux_2_28"
PYTHON_VERSION = "3.12"
LEFT_OUT = ("pyarrow",)
MAX_UNZIPPED_MB = 240  # Lambda allows 250 MB unzipped; keep a margin

Runner = Callable[[Sequence[str]], None]


def _run(command: Sequence[str]) -> None:
    subprocess.run(list(command), check=True, cwd=REPO_ROOT)


def export_command(requirements: Path) -> list[str]:
    command = [
        "uv",
        "export",
        "--quiet",
        "--frozen",
        "--no-default-groups",
        "--no-emit-project",
        "--no-hashes",
        "--no-header",
        "--no-annotate",
        "--output-file",
        str(requirements),
    ]
    for package in LEFT_OUT:
        command += ["--no-emit-package", package]
    return command


def install_command(requirements: Path, target: Path) -> list[str]:
    return [
        "uv",
        "pip",
        "install",
        "--quiet",
        "--target",
        str(target),
        "--python-platform",
        PLATFORM,
        "--python-version",
        PYTHON_VERSION,
        "--only-binary",
        ":all:",
        "--no-deps",
        "--requirement",
        str(requirements),
    ]


def folder_mb(folder: Path) -> float:
    return sum(f.stat().st_size for f in folder.rglob("*") if f.is_file()) / 1_048_576


def build_bundle(out_dir: Path = DEFAULT_BUNDLE_DIR, run: Runner = _run) -> Path:
    """Rebuild ``out_dir`` from scratch and return it."""
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)
    with tempfile.TemporaryDirectory() as tmp:
        requirements = Path(tmp) / "requirements.txt"
        run(export_command(requirements))
        run(install_command(requirements, out_dir))
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
    shutil.copytree(REPO_ROOT / "src" / "pa_agent", out_dir / "src" / "pa_agent", ignore=ignore)
    shutil.copytree(REPO_ROOT / "config", out_dir / "config", ignore=ignore)
    shutil.copytree(REPO_ROOT / "data" / "policies", out_dir / "data" / "policies", ignore=ignore)
    shutil.copy2(REPO_ROOT / "infra" / "bundle_main.py", out_dir / "main.py")
    metrics = latest_metrics(REPO_ROOT / "results")
    (out_dir / "metrics_latest.json").write_text(json.dumps(metrics, indent=2, sort_keys=True))
    for cache in [p for p in out_dir.rglob("__pycache__") if p.is_dir()]:
        shutil.rmtree(cache)
    # AgentCore asks for 644 files and 755 folders in a code package.
    for path in out_dir.rglob("*"):
        path.chmod(0o755 if path.is_dir() else 0o644)
    size = folder_mb(out_dir)
    if size > MAX_UNZIPPED_MB:
        raise RuntimeError(f"bundle is {size:.0f} MB unzipped; Lambda allows 250 MB")
    return out_dir


if __name__ == "__main__":
    bundle = build_bundle()
    print(f"{bundle}: {folder_mb(bundle):.0f} MB unzipped")
