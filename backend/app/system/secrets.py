"""Permission-restricted secret storage (excluded from standard backups).

Stores sensitive credentials (such as SMTP app passwords) in ``secrets.json``
next to ``config.json`` with mode ``0600`` on POSIX systems.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from app.system.safe_file import write_safely

SECRETS_FILE = "secrets.json"


def secrets_path(config_dir: Path) -> Path:
    return config_dir / SECRETS_FILE


def load_secrets(config_dir: Path) -> dict[str, str]:
    path = secrets_path(config_dir)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def get_secret(config_dir: Path, key: str, default: str = "") -> str:
    return load_secrets(config_dir).get(key, default)


def set_secret(config_dir: Path, key: str, value: str | None) -> None:
    path = secrets_path(config_dir)
    data = load_secrets(config_dir)
    if value is None or value == "":
        data.pop(key, None)
    else:
        data[key] = value
    write_safely(path, json.dumps(data, indent=2))
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
