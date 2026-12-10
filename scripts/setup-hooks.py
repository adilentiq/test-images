#!/usr/bin/env python3
"""Configure this checkout to use the repository-managed Git hooks."""

import subprocess
from pathlib import Path


subprocess.run(
    ["git", "config", "core.hooksPath", ".githooks"],
    check=True,
    cwd=Path(__file__).resolve().parent.parent,
)
print("Configured Git hooks at .githooks")
