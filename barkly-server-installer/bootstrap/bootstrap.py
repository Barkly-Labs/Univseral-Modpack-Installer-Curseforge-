#!/usr/bin/env python3
"""Bootstrap Barkly Server Installer."""

import os
import subprocess
import sys
import venv
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VENV = ROOT / ".venv"


def main() -> int:
    if sys.version_info < (3, 10):
        print("Python 3.10 or newer is required.", file=sys.stderr)
        print(
            "Run bootstrap/bootstrap.ps1 to install an appropriate official Python.",
            file=sys.stderr,
        )
        return 2
    if not VENV.exists():
        venv.EnvBuilder(with_pip=True).create(VENV)
    python = VENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    requirements = ROOT / "requirements.txt"
    subprocess.check_call([str(python), "-m", "pip", "install", "--upgrade", "pip"])
    subprocess.check_call(
        [str(python), "-m", "pip", "install", "-r", str(requirements)]
    )
    subprocess.check_call(
        [str(python), "-m", "installer.main"],
        cwd=str(ROOT),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
