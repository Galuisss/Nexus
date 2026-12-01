#!/usr/bin/env python3
"""Unified verification script for Nexus linting, tests, frontend assets, and packaging."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run(command: list[str], *, label: str, env: dict[str, str] | None = None) -> None:
    print(f"==> {label}: {' '.join(command)}", flush=True)
    subprocess.run(command, cwd=ROOT, check=True, env=env)


def verify_assets() -> None:
    print("==> Verify frontend asset graph", flush=True)
    sys.path.insert(0, str(ROOT / "src"))
    from nexus.assets import FrontendAssets

    assets = FrontendAssets(ROOT / "src/nexus/static")
    snap = assets.snapshot(force=True)
    precache_bytes = 0
    for url in snap.precache_assets:
        if url.startswith("/static/"):
            rel = url[len("/static/") :].split("?", 1)[0]
            rec = snap.assets[rel]
            precache_bytes += (
                len(rec.content) if rec.content is not None else rec.disk_path.stat().st_size
            )
    print(
        f"    build={snap.build_version} precache={len(snap.precache_assets)} "
        f"({precache_bytes / 1024:.1f} KiB) immutable={len(snap.immutable_assets)}"
    )


def verify_wheel() -> None:
    print("==> Verify wheel build", flush=True)
    with tempfile.TemporaryDirectory() as out_dir:
        run(["uv", "build", "--wheel", "--out-dir", out_dir], label="Build wheel")
        wheels = list(Path(out_dir).glob("*.whl"))
        if len(wheels) != 1:
            raise SystemExit(f"Expected 1 wheel, found {len(wheels)}")
        with zipfile.ZipFile(wheels[0]) as archive:
            names = set(archive.namelist())
        required = {
            "nexus/app.py",
            "nexus/assets.py",
            "nexus/static/index.html",
            "nexus/static/sw.js",
            "nexus/static/app.js",
        }
        missing = sorted(required - names)
        if missing:
            raise SystemExit(f"Wheel missing required files: {missing}")
        print(f"    wheel={wheels[0].name} ({wheels[0].stat().st_size / (1024 * 1024):.2f} MiB)")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Nexus build and test checks.")
    parser.add_argument(
        "--build", action="store_true", help="Also build and verify the Python wheel."
    )
    args = parser.parse_args()

    python = sys.executable
    run([python, "-m", "ruff", "check", "src", "tests", "scripts"], label="Ruff lint")
    run([python, "-m", "ruff", "format", "--check", "src", "tests", "scripts"], label="Ruff format")
    verify_assets()
    run([python, "-m", "unittest", "discover", "-s", "tests", "-v"], label="Python unit tests")

    node = shutil.which("node")
    if not node:
        raise SystemExit("node is required to run frontend tests")
    js_tests = sorted(str(p.relative_to(ROOT)) for p in (ROOT / "tests").glob("test_*.mjs"))
    if js_tests:
        env = {**os.environ, "PYTHON": python}
        run([node, "--test", *js_tests], label="Frontend unit tests", env=env)

    if args.build:
        verify_wheel()


if __name__ == "__main__":
    main()
