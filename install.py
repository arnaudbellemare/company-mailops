#!/usr/bin/env python3
"""One-command installer for source bundles or a published package."""

from __future__ import annotations

import os
import subprocess
import sys
import venv
from pathlib import Path


def data_home() -> Path:
    override = os.environ.get("MAILOPS_HOME", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "CompanyMailOps"
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or Path.home()) / "CompanyMailOps"
    return Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "company-mailops"


def main() -> int:
    source = Path(__file__).resolve().parent
    package = str(source) if (source / "pyproject.toml").exists() else os.environ.get("MAILOPS_PACKAGE", "velora-mailops")
    root = data_home()
    runtime = root / "runtime"
    if not (runtime / "pyvenv.cfg").exists():
        runtime.parent.mkdir(parents=True, exist_ok=True)
        venv.EnvBuilder(with_pip=True, clear=False).create(str(runtime))
    python = runtime / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    subprocess.run([str(python), "-m", "pip", "install", "--upgrade", package], check=True)
    return subprocess.run([str(python), "-m", "velora_mailops.installation", "install", *sys.argv[1:]]).returncode


if __name__ == "__main__":
    raise SystemExit(main())
