"""Read KEY=VALUE lines from the repo's .env file into os.environ (values already set win).

.env is git-ignored: it is where API keys live on your machine. Lines starting with # are
comments; surrounding quotes are removed. Nothing is ever printed.
"""
from __future__ import annotations

import os
from pathlib import Path


def find(start: Path | None = None) -> Path | None:
    """The nearest .env in `start` or a parent, stopping at the repository root."""
    here = (start or Path.cwd()).resolve()
    for d in (here, *here.parents):
        if (d / ".env").is_file():
            return d / ".env"
        if (d / ".git").exists():
            return None
    return None


def load(path: Path | None = None, environ: dict | None = None) -> list[str]:
    """Load the file; return the names that were set (never the values)."""
    env = os.environ if environ is None else environ
    path = path or find()
    if not path or not path.is_file():
        return []
    loaded = []
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key.isidentifier() and key not in env:
            env[key] = value
            loaded.append(key)
    return loaded
