"""Local preference shared by CLI and MCP recommendations."""

import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from .router import Mode


def mode_path():
    configured = os.environ.get("XDG_CONFIG_HOME")
    base = Path(configured) if configured and Path(configured).is_absolute() else Path.home() / ".config"
    return base / "agent-compass" / "router-mode"


def read_mode():
    try:
        saved = mode_path().read_text(encoding="utf-8")
    except FileNotFoundError:
        return Mode.BALANCED
    return Mode(saved.strip())


def save_mode(mode, path=None):
    write_setting(path or mode_path(), Mode(mode))


def write_setting(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(value + "\n")
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
