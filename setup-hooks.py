#!/usr/bin/env python3
"""Configure this checkout to use the repository-managed Git hooks."""

import subprocess


subprocess.run(
    ["git", "config", "core.hooksPath", ".githooks"],
    check=True,
)
print("Configured Git hooks at .githooks")
