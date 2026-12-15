"""Grok Build's own per-chat agent store.

Grok Build keeps a second copy of each agent chat in
``~/.grok/agent-host-daemon``. A stale copy overrides imported history on
launch, so after an import it is moved aside and rebuilt by the app.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

from . import db

_STORE_DIRS = ("cursor_agent_stores", "sessions")
_MARKER_KEYS = ("agentHostImportMeta:", "composerRootWriterDiagnostic:")


def get_store_root() -> Path:
    override = os.environ.get("CURSAVES_AGENT_STORE_DIR")
    return Path(override) if override else Path.home() / ".grok" / "agent-host-daemon"


def get_backup_root() -> Path:
    # Deliberately outside ~/.cursaves, which is synced to git.
    return Path.home() / ".cursaves-agent-store-backups"


def is_daemon_running() -> bool:
    try:
        result = subprocess.run(["ps", "-axo", "args"], capture_output=True, text=True)
    except FileNotFoundError:
        return False
    if result.returncode != 0:
        return False
    me = str(os.getpid())
    ignore = ("pkill", "pgrep", "grep", "cursaves", "cursor_saves", "python", "bash", "zsh", " sh ")
    return any(
        "agent-host" in line and not any(word in line for word in ignore)
        for line in result.stdout.splitlines()
        if me not in line.split()[:1]
    )


def reset_agent_store(global_db_path: Path, composer_id: str) -> list[Path]:
    """Move this chat's store aside (never deleted) and clear import markers.

    Returns the backup locations of whatever was moved.
    """
    root = get_store_root()
    backup = get_backup_root() / datetime.now().strftime("%Y%m%d_%H%M%S_%f") / composer_id
    moved: list[Path] = []
    for name in _STORE_DIRS:
        source = root / name / composer_id
        if source.exists():
            backup.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), str(backup / name))
            moved.append(backup / name)

    cdb = db.CursorDB(global_db_path)
    try:
        cdb.write_and_delete_batch(
            [], [key + composer_id for key in _MARKER_KEYS], table="cursorDiskKV"
        )
    finally:
        cdb.close()
    return moved
