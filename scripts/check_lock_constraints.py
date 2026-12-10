#!/usr/bin/env python3
"""CI guard: backend/constraints.txt is the single source of truth for versions.

Fails if
  - a package pinned in constraints.txt has another version in uv.lock (drift), or
  - a direct dependency of pyproject.toml is not pinned in constraints.txt
    (it would float in the Docker image and in CI).

Fix a drift:
  - constraints.txt is right: `cd backend && uv lock --upgrade-package <name>==<version>`;
  - uv.lock is right (Dependabot PR: it only bumps uv.lock): `--fix` rewrites the drifting
    pins of constraints.txt to the uv.lock versions; commit it on the PR branch.
"""

import re
import sys
import tomllib
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent / "backend"


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


CONSTRAINTS = BACKEND / "constraints.txt"
lock = {
    norm(p["name"]): p.get("version")
    for p in tomllib.loads((BACKEND / "uv.lock").read_text())["package"]
}

lines = CONSTRAINTS.read_text().splitlines()
if "--fix" in sys.argv[1:]:
    for i, line in enumerate(lines):
        if "==" in line and not line.lstrip().startswith("#"):
            name = line.split("==", 1)[0]
            if lock.get(norm(name)):
                lines[i] = f"{name}=={lock[norm(name)]}"
    CONSTRAINTS.write_text("\n".join(lines) + "\n")

pins = {}
for line in lines:
    if "==" in line and not line.lstrip().startswith("#"):
        name, version = line.split("==", 1)
        pins[norm(name)] = version.strip()

deps = tomllib.loads((BACKEND / "pyproject.toml").read_text())["project"][
    "dependencies"
]

errors = [
    f"{n}: constraints {v} != uv.lock {lock[n]}"
    for n, v in pins.items()
    if n in lock and lock[n] != v
]
errors += [
    f"{n}: direct dependency not pinned in constraints.txt"
    for n in (norm(re.match(r"[A-Za-z0-9_.-]+", d).group()) for d in deps)
    if n not in pins
]
for e in errors:
    print(e)
sys.exit(1 if errors else 0)
