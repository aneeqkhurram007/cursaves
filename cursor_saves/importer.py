"""Import operations -- writes to Cursor's databases with safety checks."""

import gzip
import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote, unquote

from . import agent_store, content, db, paths


def _get_shard_paths(base_path: Path) -> list[Path]:
    """Return ordered shard paths for a sharded snapshot, or empty list."""
    shards = sorted(base_path.parent.glob(f"{base_path.name}.*"))
    return [s for s in shards if s.suffix.lstrip(".").isdigit()]


def read_snapshot_file(path: Path) -> dict:
    """Read a snapshot file (supports .json, .json.gz, and sharded .json.gz.NN).

    Also accepts a format-4 store manifest, which is rebuilt from its packs.
    """
    if path.suffix == ".gz" and path.parent.parent.name == "chats" and path.exists():
        from . import store as _store

        if _store.is_manifest(path):
            return _store.store_for_manifest(path).load_chat(path)
    if path.suffix == ".gz":
        # Check for shards first
        shards = _get_shard_paths(path)
        if shards and not path.exists():
            compressed = b"".join(s.read_bytes() for s in shards)
            raw = gzip.decompress(compressed)
            return json.loads(raw)
        with gzip.open(path, "rt", encoding="utf-8") as f:
            return json.load(f)
    else:
        return json.loads(path.read_text())


def list_snapshot_files(directory: Path) -> list[Path]:
    """List all logical snapshot files in a directory.

    Returns one Path per snapshot. For sharded snapshots (*.json.gz.00, .01, ...),
    returns the base path (*.json.gz) even though that file doesn't exist on disk.
    Excludes .meta.json sidecar files.
    """
    files = set()
    for f in directory.glob("*.json"):
        if not f.name.endswith(".meta.json"):
            files.add(f)
    files.update(directory.glob("*.json.gz"))

    # Detect sharded snapshots: *.json.gz.00 indicates a sharded set
    for f in directory.glob("*.json.gz.00"):
        base = f.parent / f.name[:-3]  # strip ".00"
        files.add(base)

    # Remove individual shard files from the set (they're represented by the base)
    files = {f for f in files if not (f.suffix.lstrip(".").isdigit() and ".json.gz." in f.name)}

    return sorted(files)


def read_snapshot_meta(snapshot_path: Path) -> dict:
    """Read snapshot metadata from the sidecar .meta.json file.

    Falls back to reading the full snapshot if no sidecar exists, or if an
    older sidecar lacks ``bubbleCount`` and reports ``messageCount == 0``
    (which happens for bubble-only snapshots exported by older versions).

    Returns a dict with: composerId, name, messageCount, bubbleCount,
    headerCount, hasConversationContent, exportedAt, sourceMachine,
    sourceProjectPath, projectIdentifier.
    """
    # Try sidecar first (instant)
    stem = snapshot_path.stem
    if stem.endswith(".json"):
        stem = stem[:-5]
    meta_path = snapshot_path.parent / f"{stem}.meta.json"
    sidecar_meta: Optional[dict] = None
    if meta_path.exists():
        try:
            loaded = json.loads(meta_path.read_text())
            if isinstance(loaded, dict):
                sidecar_meta = loaded
        except (json.JSONDecodeError, OSError):
            pass

    # Use sidecar directly when it has explicit new fields, or is a legacy
    # sidecar with a non-zero messageCount. Recompute when an old sidecar
    # reports 0 messages without bubbleCount (might be a bubble-only chat).
    if sidecar_meta is not None:
        has_new_fields = "bubbleCount" in sidecar_meta
        legacy_count = sidecar_meta.get("messageCount", 0)
        if has_new_fields or (isinstance(legacy_count, int) and legacy_count > 0):
            return sidecar_meta

    # Fallback: read full snapshot (recomputes accurate bubble/header counts)
    try:
        data = read_snapshot_file(snapshot_path)
        meta = content.build_snapshot_metadata(data)
        if sidecar_meta and sidecar_meta.get("shardCount") is not None:
            meta["shardCount"] = sidecar_meta["shardCount"]
        return meta
    except Exception:
        if sidecar_meta is not None:
            return sidecar_meta
        return {
            "composerId": stem,
            "name": None,
            "messageCount": 0,
            "bubbleCount": 0,
            "headerCount": 0,
            "hasConversationContent": False,
            "exportedAt": None,
            "sourceMachine": None,
            "sourceProjectPath": None,
        }


def is_cursor_running() -> bool:
    """Check if the main Cursor app process is running.

    On macOS, pgrep -x fails because the comm field is truncated to 16
    characters. Instead we parse `ps -axo args` and look for the main
    Cursor executable while excluding helpers, crash handlers, and the
    macOS CursorUIViewService system process.
    """
    try:
        result = subprocess.run(
            ["ps", "-axo", "args"],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            return False
        for line in result.stdout.splitlines():
            is_main_app = (
                "Cursor.app/Contents/MacOS/Cursor" in line
                or "Grok Build.app/Contents/MacOS/" in line
            )
            if is_main_app and "Helper" not in line and "Frameworks" not in line:
                return True
        return False
    except FileNotFoundError:
        return False


_SKIP_REWRITE_KEYS = frozenset({"conversationState"})


def _is_windows_drive_path(path: str) -> bool:
    """Return True if path starts with a Windows drive prefix like 'C:\\' or 'C:/'."""
    return len(path) >= 2 and path[0].isalpha() and path[1] == ":"


def _strip_trailing_separators(path: str) -> str:
    """Strip trailing / or \\ unless path is a filesystem root."""
    if not path:
        return ""
    if path in ("/", "\\"):
        return path
    if _is_windows_drive_path(path) and len(path) <= 3:
        return path
    return path.rstrip("/\\")


def _get_workspace_remote_authority(ws_dir: Optional[Path]) -> Optional[str]:
    """Return the raw remote authority if ``ws_dir`` is a ``vscode-remote://`` workspace, else None."""
    if ws_dir is None:
        return None
    ws_json = ws_dir / "workspace.json"
    if not ws_json.exists():
        return None
    try:
        data = json.loads(ws_json.read_text())
    except (json.JSONDecodeError, OSError):
        return None
    folder_uri = data.get("folder", data.get("workspace", ""))
    if isinstance(folder_uri, str) and folder_uri.startswith("vscode-remote://"):
        parts = folder_uri.split("/", 3)
        if len(parts) >= 3 and parts[2]:
            return parts[2]
    return None


def _rewrite_path_string(
    value: str,
    old_prefix: str,
    new_prefix: str,
    target_remote_authority: Optional[str] = None,
) -> str:
    """Boundary-aware explicit path rewriting for a single string value.

    Only rewrites strings that represent an exact project path, a subpath
    beneath the project path, or a ``file://`` / ``vscode-remote://`` URI
    rooted at the project path. Does not rewrite arbitrary prose or sibling
    directories (e.g., ``/Users/a/app`` will not match ``/Users/a/app-v2``).

    For ``vscode-remote://`` URIs referencing ``old_prefix``:
      - When targeting a local workspace (``target_remote_authority is None``),
        converts to a valid local ``file://`` URI rather than emitting an
        invalid hybrid ``vscode-remote://wsl+.../Users/...`` URI.
      - When targeting a remote workspace (``target_remote_authority`` set),
        rewrites to ``vscode-remote://{target_remote_authority}{new_path}``.
    """
    old_clean = _strip_trailing_separators(old_prefix)
    new_clean = _strip_trailing_separators(new_prefix)
    if not old_clean or not new_clean or old_clean == new_clean:
        return value

    old_posix = old_clean.replace("\\", "/")
    old_win = old_clean.replace("/", "\\")
    new_posix = new_clean.replace("\\", "/")
    target_sep = "\\" if (_is_windows_drive_path(new_clean) and "\\" in new_clean) else "/"

    # 1. file:// URI
    if value.startswith("file://"):
        raw_rest = value[len("file://"):]
        had_encoded_spaces = "%20" in raw_rest
        decoded_rest = unquote(raw_rest)

        # Windows file URIs look like file:///C:/Users/... -> decoded_rest starts with /C:/...
        candidate = decoded_rest
        if _is_windows_drive_path(old_posix) and candidate.startswith("/") and _is_windows_drive_path(candidate[1:]):
            candidate = candidate[1:]

        matched_rel: Optional[str] = None
        if candidate == old_posix:
            matched_rel = ""
        elif candidate.startswith(old_posix + "/"):
            matched_rel = candidate[len(old_posix) + 1:]

        if matched_rel is not None:
            if target_remote_authority and not _is_windows_drive_path(new_posix):
                rebuilt_remote = new_posix + (f"/{matched_rel}" if matched_rel else "")
                if had_encoded_spaces:
                    rebuilt_remote = quote(rebuilt_remote, safe="/:")
                return f"vscode-remote://{target_remote_authority}{rebuilt_remote}"
            if _is_windows_drive_path(new_posix):
                rebuilt = "/" + new_posix + (f"/{matched_rel}" if matched_rel else "")
            else:
                rebuilt = new_posix + (f"/{matched_rel}" if matched_rel else "")
            if had_encoded_spaces:
                rebuilt = quote(rebuilt, safe="/:")
            return "file://" + rebuilt
        return value

    # 2. vscode-remote:// URI (e.g., vscode-remote://wsl%2Bubuntu/home/user/proj/a.py)
    if value.startswith("vscode-remote://"):
        parts = value.split("/", 3)
        if len(parts) < 4:
            return value
        remote_path = "/" + parts[3]
        decoded_remote = unquote(remote_path)
        had_encoded_spaces = "%20" in remote_path

        matched_rel = None
        if decoded_remote == old_posix:
            matched_rel = ""
        elif decoded_remote.startswith(old_posix + "/"):
            matched_rel = decoded_remote[len(old_posix) + 1:]

        if matched_rel is not None:
            if target_remote_authority:
                if _is_windows_drive_path(new_posix):
                    return value
                rebuilt_path = new_posix + (f"/{matched_rel}" if matched_rel else "")
                if had_encoded_spaces:
                    rebuilt_path = quote(rebuilt_path, safe="/:")
                return f"vscode-remote://{target_remote_authority}{rebuilt_path}"

            # Local destination workspace: emit a valid file:// URI, never a
            # broken hybrid vscode-remote://<source-host>/<local-path> URI.
            if _is_windows_drive_path(new_posix):
                rebuilt = "/" + new_posix + (f"/{matched_rel}" if matched_rel else "")
            else:
                rebuilt = new_posix + (f"/{matched_rel}" if matched_rel else "")
            if had_encoded_spaces:
                rebuilt = quote(rebuilt, safe="/:")
            return "file://" + rebuilt
        return value

    # 3. Direct filesystem path (exact match or subpath at separator boundary)
    if value == old_clean or value == old_posix or value == old_win:
        return new_clean

    for prefix, sep in ((old_posix, "/"), (old_win, "\\"), (old_win, "/")):
        if value.startswith(prefix + sep):
            rel = value[len(prefix) + 1:]
            if target_sep == "\\":
                rel_conv = rel.replace("/", "\\")
            else:
                rel_conv = rel.replace("\\", "/")
            return new_clean + target_sep + rel_conv

    return value


def _is_matching_vscode_remote_uri_dict(
    data: dict,
    old_prefix: str,
) -> bool:
    """Return True if ``data`` is a structured VS Code URI dict with scheme
    ``vscode-remote`` whose path/fsPath/external targets ``old_prefix``."""
    if data.get("scheme") != "vscode-remote":
        return False
    old_clean = _strip_trailing_separators(old_prefix)
    if not old_clean:
        return False
    old_posix = old_clean.replace("\\", "/")
    for key in ("path", "fsPath"):
        val = data.get(key)
        if isinstance(val, str):
            norm = val.replace("\\", "/")
            if norm == old_posix or norm.startswith(old_posix + "/"):
                return True
    ext = data.get("external")
    if isinstance(ext, str) and ext.startswith("vscode-remote://"):
        parts = ext.split("/", 3)
        if len(parts) >= 4:
            decoded = unquote("/" + parts[3])
            if decoded == old_posix or decoded.startswith(old_posix + "/"):
                return True
    return False


def rewrite_paths(
    data: Any,
    old_prefix: str,
    new_prefix: str,
    target_remote_authority: Optional[str] = None,
) -> Any:
    """Recursively rewrite absolute project paths in conversation data.

    Uses field-aware URI dict handling and boundary-aware path/URI matching for
    explicit ``old_prefix`` -> ``new_prefix`` mapping. Skips binary/encoded
    fields like ``conversationState`` (base64-encoded protobuf) that should
    never be modified.
    """
    if isinstance(data, str):
        return _rewrite_path_string(
            data, old_prefix, new_prefix, target_remote_authority=target_remote_authority
        )
    elif isinstance(data, dict):
        if _is_matching_vscode_remote_uri_dict(data, old_prefix):
            rewritten = {
                k: (
                    v
                    if k in _SKIP_REWRITE_KEYS
                    else rewrite_paths(
                        v, old_prefix, new_prefix, target_remote_authority=target_remote_authority
                    )
                )
                for k, v in data.items()
            }
            if target_remote_authority:
                rewritten["scheme"] = "vscode-remote"
                rewritten["authority"] = unquote(target_remote_authority)
            else:
                rewritten["scheme"] = "file"
                rewritten.pop("authority", None)
            return rewritten

        return {
            k: (
                v
                if k in _SKIP_REWRITE_KEYS
                else rewrite_paths(
                    v, old_prefix, new_prefix, target_remote_authority=target_remote_authority
                )
            )
            for k, v in data.items()
        }
    elif isinstance(data, list):
        return [
            rewrite_paths(
                item, old_prefix, new_prefix, target_remote_authority=target_remote_authority
            )
            for item in data
        ]
    else:
        return data


def find_or_create_workspace(project_path: str) -> Path:
    """Find an existing workspace dir for the project, or create a new one.

    Returns the workspace directory path.
    """
    # Check for existing workspace
    existing = paths.find_workspace_dirs_for_project(project_path)
    if existing:
        return existing[0]  # Use the most recent one

    # Create a new workspace directory
    ws_storage = paths.get_workspace_storage_dir()
    ws_id = uuid.uuid4().hex  # Random 32-char hex ID
    ws_dir = ws_storage / ws_id
    ws_dir.mkdir(parents=True, exist_ok=True)

    # Create workspace.json
    folder_uri = "file://" + os.path.normpath(project_path)
    ws_json = ws_dir / "workspace.json"
    ws_json.write_text(json.dumps({"folder": folder_uri}))

    # Create an empty state.vscdb
    _init_workspace_db(ws_dir / "state.vscdb")

    return ws_dir


def _init_workspace_db(db_path: Path):
    """Create a minimal state.vscdb with the required tables."""
    import sqlite3

    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE IF NOT EXISTS ItemTable (key TEXT UNIQUE, value BLOB)")
    conn.execute("CREATE TABLE IF NOT EXISTS cursorDiskKV (key TEXT UNIQUE, value BLOB)")
    conn.commit()
    conn.close()


_MAX_SAMPLE_MISMATCH_IDS = 5


@dataclass(frozen=True)
class ConflictDiagnostics:
    """Read-only diagnostic details for a local-vs-incoming conflict check."""

    status: str
    reason: str
    local_bubble_count: int = 0
    incoming_bubble_count: int = 0
    shared_bubble_count: int = 0
    local_only_bubble_count: int = 0
    incoming_only_bubble_count: int = 0
    mismatched_payload_count: int = 0
    mismatched_payload_sample_ids: tuple[str, ...] = ()
    local_header_count: int = 0
    incoming_header_count: int = 0
    local_only_header_count: int = 0
    incoming_only_header_count: int = 0


def format_conflict_diagnostics(diag: ConflictDiagnostics) -> str:
    """Format ConflictDiagnostics as concise multi-line text for CLI output.

    Shows counts, the exact triggering condition, and (when payload hashes
    differ) only a small sample of bubble IDs — never conversation content.
    """
    lines = [
        "  Conflict diagnostics:",
        f"    Condition:         {diag.reason}",
        (
            f"    Bubble IDs:        local={diag.local_bubble_count}, "
            f"incoming={diag.incoming_bubble_count}, "
            f"shared={diag.shared_bubble_count}, "
            f"local_only={diag.local_only_bubble_count}, "
            f"incoming_only={diag.incoming_only_bubble_count}"
        ),
    ]
    if diag.mismatched_payload_count > 0:
        sample_str = ", ".join(diag.mismatched_payload_sample_ids)
        suffix = (
            f" (showing {len(diag.mismatched_payload_sample_ids)} of "
            f"{diag.mismatched_payload_count}: {sample_str})"
            if diag.mismatched_payload_count > len(diag.mismatched_payload_sample_ids)
            else f" (examples: {sample_str})"
        )
        lines.append(
            f"    Payload hashes:    {diag.mismatched_payload_count} shared ID(s) differ{suffix}"
        )
    else:
        lines.append("    Payload hashes:    0 shared ID(s) differ")

    lines.append(
        f"    Header IDs:        local={diag.local_header_count}, "
        f"incoming={diag.incoming_header_count}, "
        f"local_only={diag.local_only_header_count}, "
        f"incoming_only={diag.incoming_only_header_count}"
    )
    return "\n".join(lines)


def _check_conflict_detailed(
    global_db_path: Path,
    composer_id: str,
    incoming_bubble_ids: set[str],
    incoming_header_ids: Optional[set[str]] = None,
    incoming_bubbles: Optional[dict[str, Any]] = None,
    incoming_composer_data: Optional[dict[str, Any]] = None,
) -> ConflictDiagnostics:
    """Compare local chat state against incoming snapshot and return full diagnostics.

    Read-only: inspects a temporary copy of ``global_db_path`` via ``CursorDB``
    and never modifies any database.
    """
    inc_header_ids = set(incoming_header_ids) if incoming_header_ids else set()

    if not global_db_path.exists():
        return ConflictDiagnostics(
            status="new",
            reason="global_db_not_found",
            incoming_bubble_count=len(incoming_bubble_ids),
            incoming_only_bubble_count=len(incoming_bubble_ids),
            incoming_header_count=len(inc_header_ids),
            incoming_only_header_count=len(inc_header_ids),
        )

    with db.CursorDB(global_db_path) as cdb:
        local_keys = cdb.list_keys(f"bubbleId:{composer_id}:")
        local_data = cdb.get_json(f"composerData:{composer_id}")

        if not local_keys and local_data is None:
            return ConflictDiagnostics(
                status="new",
                reason="conversation_not_in_local_db",
                incoming_bubble_count=len(incoming_bubble_ids),
                incoming_only_bubble_count=len(incoming_bubble_ids),
                incoming_header_count=len(inc_header_ids),
                incoming_only_header_count=len(inc_header_ids),
            )

        prefix_len = len(f"bubbleId:{composer_id}:")
        local_bubble_ids = {k[prefix_len:] for k in local_keys}
        local_header_ids = content.extract_header_ids(local_data)

        shared_bubbles = local_bubble_ids & incoming_bubble_ids
        local_only_bubbles = local_bubble_ids - incoming_bubble_ids
        incoming_only_bubbles = incoming_bubble_ids - local_bubble_ids

        local_only_headers = local_header_ids - inc_header_ids
        incoming_only_headers = inc_header_ids - local_header_ids

        def _make_diag(
            status: str,
            reason: str,
            mismatched_ids: Optional[list[str]] = None,
        ) -> ConflictDiagnostics:
            mismatched = mismatched_ids or []
            return ConflictDiagnostics(
                status=status,
                reason=reason,
                local_bubble_count=len(local_bubble_ids),
                incoming_bubble_count=len(incoming_bubble_ids),
                shared_bubble_count=len(shared_bubbles),
                local_only_bubble_count=len(local_only_bubbles),
                incoming_only_bubble_count=len(incoming_only_bubbles),
                mismatched_payload_count=len(mismatched),
                mismatched_payload_sample_ids=tuple(mismatched[:_MAX_SAMPLE_MISMATCH_IDS]),
                local_header_count=len(local_header_ids),
                incoming_header_count=len(inc_header_ids),
                local_only_header_count=len(local_only_headers),
                incoming_only_header_count=len(incoming_only_headers),
            )

        local_cmap = (
            local_data.get("conversationMap")
            if isinstance(local_data, dict) and isinstance(local_data.get("conversationMap"), dict)
            else {}
        )
        inc_cmap = (
            incoming_composer_data.get("conversationMap")
            if isinstance(incoming_composer_data, dict)
            and isinstance(incoming_composer_data.get("conversationMap"), dict)
            else {}
        )

        # Case 1: Both sides have bubble IDs (primary path)
        if local_bubble_ids and incoming_bubble_ids:
            mismatched_bubble_ids: list[str] = []
            if incoming_bubbles is not None:
                for bid in sorted(shared_bubbles):
                    local_bubble = cdb.get_json(f"bubbleId:{composer_id}:{bid}")
                    inc_bubble = incoming_bubbles.get(bid)
                    if content.canonical_json_hash(local_bubble) != content.canonical_json_hash(inc_bubble):
                        mismatched_bubble_ids.append(bid)

            if mismatched_bubble_ids:
                return _make_diag(
                    "diverged",
                    "shared_bubble_payload_hash_mismatch",
                    mismatched_bubble_ids,
                )

            if local_only_bubbles and incoming_only_bubbles:
                return _make_diag("diverged", "both_sides_have_unique_bubble_ids")
            if local_only_bubbles:
                return _make_diag("local_ahead", "local_has_additional_bubble_ids")
            if incoming_only_bubbles:
                return _make_diag("incoming_newer", "incoming_has_additional_bubble_ids")

            # Same bubble IDs and matching payloads: check header IDs as tie-breaker
            if local_only_headers and incoming_only_headers:
                return _make_diag("diverged", "both_sides_have_unique_header_ids")
            if incoming_only_headers:
                return _make_diag("incoming_newer", "incoming_has_additional_header_ids")
            if local_only_headers:
                return _make_diag("local_ahead", "local_has_additional_header_ids")
            return _make_diag("identical", "identical_bubbles_and_headers")

        # Case 2: Local has bubbles, incoming has NO bubbles
        if local_bubble_ids and not incoming_bubble_ids:
            if inc_header_ids:
                local_known = local_bubble_ids | local_header_ids
                if inc_header_ids - local_known:
                    return _make_diag(
                        "diverged",
                        "incoming_headers_contain_ids_missing_from_local_bubbles",
                    )
                return _make_diag("local_ahead", "local_bubbles_cover_incoming_headers")
            if inc_cmap:
                inc_map_ids = set(inc_cmap.keys())
                if inc_map_ids - local_bubble_ids:
                    return _make_diag(
                        "diverged",
                        "incoming_conversation_map_contains_ids_missing_from_local_bubbles",
                    )
                return _make_diag("local_ahead", "local_bubbles_cover_incoming_conversation_map")
            # Incoming has no bubbles, no headers, and no conversationMap -> cannot safely overwrite
            return _make_diag("ambiguous", "incoming_has_no_comparable_ids")

        # Case 3: Local has NO bubbles, incoming has bubbles
        if not local_bubble_ids and incoming_bubble_ids:
            if local_header_ids:
                if local_header_ids - incoming_bubble_ids:
                    return _make_diag(
                        "diverged",
                        "local_headers_contain_ids_missing_from_incoming_bubbles",
                    )
                return _make_diag("incoming_newer", "incoming_bubbles_cover_local_headers")
            if local_cmap:
                local_map_ids = set(local_cmap.keys())
                if local_map_ids - incoming_bubble_ids:
                    return _make_diag(
                        "diverged",
                        "local_conversation_map_contains_ids_missing_from_incoming_bubbles",
                    )
                return _make_diag("incoming_newer", "incoming_bubbles_cover_local_conversation_map")
            # Local only had an empty composerData stub with no content
            return _make_diag("incoming_newer", "local_stub_has_no_bubbles_or_headers")

        # Case 4: Neither side has bubble IDs — use header IDs fallback
        if local_header_ids or inc_header_ids:
            if local_only_headers and incoming_only_headers:
                return _make_diag("diverged", "both_sides_have_unique_header_ids")
            if local_only_headers:
                return _make_diag("local_ahead", "local_has_additional_header_ids")
            if incoming_only_headers:
                return _make_diag("incoming_newer", "incoming_has_additional_header_ids")

            # Same header IDs: verify payload equality when conversationMap/composerData available
            if local_cmap or inc_cmap:
                if content.canonical_json_hash(local_cmap) != content.canonical_json_hash(inc_cmap):
                    return _make_diag("diverged", "conversation_map_payload_hash_mismatch")
            elif incoming_composer_data is not None and local_data is not None:
                if content.canonical_json_hash(
                    local_data.get("fullConversationHeadersOnly")
                ) != content.canonical_json_hash(
                    incoming_composer_data.get("fullConversationHeadersOnly")
                ):
                    return _make_diag("diverged", "header_list_payload_hash_mismatch")
            return _make_diag("identical", "identical_headers")

        # Case 5: Both bubble IDs and header IDs are empty — check legacy conversationMap
        if local_cmap or inc_cmap:
            local_map_ids = set(local_cmap.keys())
            inc_map_ids = set(inc_cmap.keys())
            shared_map = local_map_ids & inc_map_ids
            mismatched_map_ids = [
                mid
                for mid in sorted(shared_map)
                if content.canonical_json_hash(local_cmap[mid]) != content.canonical_json_hash(inc_cmap[mid])
            ]
            if mismatched_map_ids:
                return _make_diag(
                    "diverged",
                    "shared_conversation_map_payload_hash_mismatch",
                    mismatched_map_ids,
                )
            local_only = local_map_ids - inc_map_ids
            incoming_only = inc_map_ids - local_map_ids
            if local_only and incoming_only:
                return _make_diag("diverged", "both_sides_have_unique_conversation_map_ids")
            if local_only:
                return _make_diag("local_ahead", "local_has_additional_conversation_map_ids")
            if incoming_only:
                return _make_diag("incoming_newer", "incoming_has_additional_conversation_map_ids")
            return _make_diag("identical", "identical_conversation_map")

        # Both sides have zero comparable IDs — never claim identical or overwrite blindly
        return _make_diag("ambiguous", "no_comparable_ids_on_either_side")


def _check_conflict(
    global_db_path: Path,
    composer_id: str,
    incoming_bubble_ids: set[str],
    incoming_header_ids: Optional[set[str]] = None,
    incoming_bubbles: Optional[dict[str, Any]] = None,
    incoming_composer_data: Optional[dict[str, Any]] = None,
) -> str:
    """Compare local chat state against incoming snapshot using content IDs and hashes.

    Uses stable bubble IDs as the primary comparison when both local and incoming
    bubble-ID sets are available, and checks canonical payload hashes for shared
    IDs so equal IDs with mutated content are detected as ``"diverged"``.

    Falls back safely to ``fullConversationHeadersOnly`` and legacy
    ``conversationMap`` when bubble IDs are absent on either side. Never
    assumes ``"local_ahead"`` merely because incoming bubble IDs are empty, and
    never assumes ``"identical"`` merely because both ID sets are empty.

    Returns one of:
      "new"            - chat doesn't exist locally
      "identical"      - same content IDs and matching payloads in both
      "incoming_newer" - incoming is a strict superset of local with matching overlap
      "local_ahead"    - local is a strict superset of incoming with matching overlap
      "diverged"       - each side has unique IDs or overlapping IDs have differing payloads
      "ambiguous"      - neither side has comparable IDs/hashes to decide safely
    """
    return _check_conflict_detailed(
        global_db_path,
        composer_id,
        incoming_bubble_ids,
        incoming_header_ids=incoming_header_ids,
        incoming_bubbles=incoming_bubbles,
        incoming_composer_data=incoming_composer_data,
    ).status


def _restore_transcript(
    composer_id: str,
    transcript: Optional[str],
    target_project_path: str,
    replace_existing: bool = False,
) -> tuple[bool, str]:
    """Restore a conversation transcript into the native transcript directory if present.

    Does not create arbitrary directories or guess paths. By default
    (``replace_existing=False``), refuses to overwrite an existing transcript
    with different content. When ``replace_existing=True``, backs up the
    existing transcript before atomically replacing it.

    Returns ``(ok, status)`` where status is one of:
      - ``"absent"`` (snapshot has no transcript)
      - ``"unsupported_no_dir"`` (target native transcript directory does not exist)
      - ``"identical"`` (existing transcript matches snapshot)
      - ``"restored:<path>"`` (written atomically)
      - ``"replaced:<path>:backup:<backup_path>"`` (backed up and atomically replaced)
      - ``"conflict:<path>"`` (existing transcript differs; not overwritten)
      - ``"error:<message>"`` (I/O failure)
    """
    if transcript is None:
        return True, "absent"

    transcript_dir = paths.find_transcript_dir(target_project_path)
    if transcript_dir is None:
        return True, "unsupported_no_dir"

    paths.assert_path_in_sandbox(transcript_dir, "transcript_dir")
    target_file = transcript_dir / f"{composer_id}.txt"
    paths.assert_path_in_sandbox(target_file, "transcript_file")
    backup_file: Optional[Path] = None
    if target_file.exists():
        try:
            existing = target_file.read_text(encoding="utf-8")
        except OSError as exc:
            return False, f"error:{exc}"
        if existing == transcript:
            return True, "identical"
        if not replace_existing:
            return False, f"conflict:{target_file}"
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_file = transcript_dir / f"{composer_id}.txt.backup_{timestamp}"
        paths.assert_path_in_sandbox(backup_file, "transcript_backup_file")
        try:
            shutil.copy2(target_file, backup_file)
        except OSError as exc:
            return False, f"error:backup failed: {exc}"

    # Atomic write into existing transcript_dir
    tmp_path: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(transcript_dir),
            prefix=f".{composer_id}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp.write(transcript)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp_path = tmp.name
        paths.assert_path_in_sandbox(Path(tmp_path), "transcript_tmp_file")
        os.replace(tmp_path, target_file)
        if backup_file is not None:
            return True, f"replaced:{target_file}:backup:{backup_file}"
        return True, f"restored:{target_file}"
    except paths.SandboxViolationError:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise
    except OSError as exc:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        return False, f"error:{exc}"


def preflight_import(
    snapshot_path: Path,
    target_project_path: str,
    target_workspace_dir: Optional[Path] = None,
    replace_existing: bool = False,
) -> dict[str, Any]:
    """Strictly read-only preflight check for importing a single snapshot.

    Resolves and validates every database, workspace, backup, and transcript
    path that an import would touch without creating directories, creating
    database files, or modifying anything on disk.

    When sandbox mode is active (``paths.get_sandbox_root() is not None``),
    enforces resolved-path containment (including symlinks) on all resolved
    writable targets and fails closed if required sandbox files/workspaces
    are missing.
    """
    errors: list[str] = []
    sandbox_root = paths.get_sandbox_root()

    # Load and validate snapshot (read-only)
    composer_id: Optional[str] = None
    snapshot_has_transcript = False
    snapshot_summary: Optional[content.ConversationContentSummary] = None
    snapshot: Optional[dict[str, Any]] = None
    try:
        snapshot = read_snapshot_file(snapshot_path)
        valid, validation_err = content.validate_snapshot(snapshot)
        if not valid:
            errors.append(f"Invalid snapshot: {validation_err}")
        else:
            _, blob_err = content.decode_agent_blobs(snapshot.get("agentBlobs"))
            if blob_err is not None:
                errors.append(f"Invalid agent blobs: {blob_err}")
            composer_id = snapshot["composerId"]
            snapshot_has_transcript = snapshot.get("transcript") is not None
            snapshot_summary = content.summarize_snapshot_content(snapshot)
    except (json.JSONDecodeError, OSError, gzip.BadGzipFile) as exc:
        errors.append(f"Error reading snapshot: {exc}")

    target_path = os.path.normpath(target_project_path)

    # Resolve storage paths (read-only; never creates dirs or DBs)
    cursor_user_dir: Optional[Path] = None
    global_db_path: Optional[Path] = None
    ws_storage_dir: Optional[Path] = None
    ws_dir: Optional[Path] = None
    projects_dir: Optional[Path] = None
    transcript_dir: Optional[Path] = None
    transcript_file: Optional[Path] = None

    try:
        cursor_user_dir = paths.get_cursor_user_dir()
        global_db_path = paths.get_global_db_path()
        ws_storage_dir = paths.get_workspace_storage_dir()
        projects_dir = paths.get_cursor_projects_dir()

        if target_workspace_dir is not None:
            ws_dir = target_workspace_dir
            paths.assert_path_in_sandbox(ws_dir, "workspace_dir")
        else:
            matches = paths.find_workspace_dirs_for_project(target_path)
            ws_dir = matches[0] if matches else None

        transcript_dir = paths.find_transcript_dir(target_path)
        if transcript_dir is not None and composer_id:
            transcript_file = transcript_dir / f"{composer_id}.txt"
            paths.assert_path_in_sandbox(transcript_file, "transcript_file")

        # Validate containment and required regular files when sandbox mode is active
        if sandbox_root is not None:
            paths.assert_path_in_sandbox(global_db_path.parent, "global_backup_dir")
            paths.assert_path_in_sandbox(global_db_path, "global_db")
            for suffix in ("-wal", "-shm"):
                paths.assert_path_in_sandbox(
                    global_db_path.parent / (global_db_path.name + suffix),
                    f"global_db{suffix}",
                )
            if not global_db_path.exists() or not global_db_path.is_file():
                errors.append(f"Sandbox global DB not found (or not a regular file): {global_db_path}")

            if ws_dir is None:
                errors.append(
                    f"Sandbox workspace could not be resolved for '{target_path}' "
                    f"(sandbox mode never creates a new workspace; specify --workspace <hash>)."
                )
            else:
                paths.assert_path_in_sandbox(ws_dir, "workspace_dir")
                ws_meta = ws_dir / "workspace.json"
                ws_db = ws_dir / "state.vscdb"
                paths.assert_path_in_sandbox(ws_meta, "workspace_metadata")
                paths.assert_path_in_sandbox(ws_db, "workspace_db")
                for suffix in ("-wal", "-shm"):
                    paths.assert_path_in_sandbox(
                        ws_dir / (ws_db.name + suffix),
                        f"workspace_db{suffix}",
                    )
                if not ws_dir.exists() or not ws_dir.is_dir():
                    errors.append(f"Sandbox workspace directory not found: {ws_dir}")
                if not ws_meta.exists() or not ws_meta.is_file():
                    errors.append(f"Sandbox workspace metadata not found (or not a regular file): {ws_meta}")
                if not ws_db.exists() or not ws_db.is_file():
                    errors.append(f"Sandbox workspace DB not found (or not a regular file): {ws_db}")
    except paths.SandboxViolationError as exc:
        errors.append(str(exc))

    # Optional read-only conflict check if snapshot and global DB are readable
    conflict_status: Optional[str] = None
    conflict_reason: Optional[str] = None
    if not errors and snapshot is not None and composer_id and global_db_path and global_db_path.exists():
        source_path = snapshot.get("sourceProjectPath") or ""
        target_remote_authority = _get_workspace_remote_authority(ws_dir)
        composer_data = snapshot["composerData"]
        bubble_entries = snapshot.get("bubbleEntries") or {}
        if source_path and source_path != target_path:
            composer_data = rewrite_paths(
                composer_data, source_path, target_path,
                target_remote_authority=target_remote_authority,
            )
            if bubble_entries:
                bubble_entries = {
                    bid: rewrite_paths(
                        bdata, source_path, target_path,
                        target_remote_authority=target_remote_authority,
                    )
                    for bid, bdata in bubble_entries.items()
                }
        incoming_header_ids = {
            h.get("bubbleId")
            for h in composer_data.get("fullConversationHeadersOnly", [])
            if isinstance(h, dict) and h.get("bubbleId")
        }
        diag = _check_conflict_detailed(
            global_db_path,
            composer_id,
            set(bubble_entries.keys()),
            incoming_header_ids=incoming_header_ids,
            incoming_bubbles=bubble_entries,
            incoming_composer_data=composer_data,
        )
        conflict_status = diag.status
        conflict_reason = diag.reason

    def _res(p: Optional[Path]) -> Optional[str]:
        return str(p.resolve(strict=False)) if p is not None else None

    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "sandbox_root": _res(sandbox_root),
        "replace_existing": replace_existing,
        "snapshot_path": _res(snapshot_path),
        "composer_id": composer_id,
        "target_project_path": target_path,
        "cursor_user_dir": _res(cursor_user_dir),
        "global_db": _res(global_db_path),
        "global_db_exists": bool(global_db_path and global_db_path.exists()),
        "global_backup_dir": _res(global_db_path.parent) if global_db_path else None,
        "workspace_storage_dir": _res(ws_storage_dir),
        "workspace_dir": _res(ws_dir),
        "workspace_dir_exists": bool(ws_dir and ws_dir.exists()),
        "workspace_db": _res(ws_dir / "state.vscdb") if ws_dir else None,
        "workspace_db_exists": bool(ws_dir and (ws_dir / "state.vscdb").exists()),
        "workspace_metadata": _res(ws_dir / "workspace.json") if ws_dir else None,
        "workspace_metadata_exists": bool(ws_dir and (ws_dir / "workspace.json").exists()),
        "workspace_backup_dir": _res(ws_dir),
        "projects_dir": _res(projects_dir),
        "projects_dir_exists": bool(projects_dir and projects_dir.exists()),
        "transcript_dir": _res(transcript_dir),
        "transcript_file": _res(transcript_file),
        "transcript_file_exists": bool(transcript_file and transcript_file.exists()),
        "transcript_backup_dir": _res(transcript_dir),
        "snapshot_has_transcript": snapshot_has_transcript,
        "conflict_status": conflict_status,
        "conflict_reason": conflict_reason,
        "snapshot_bubbles": snapshot_summary.bubble_count if snapshot_summary else 0,
        "snapshot_headers": snapshot_summary.header_count if snapshot_summary else 0,
    }


def format_preflight_report(report: dict[str, Any]) -> str:
    """Format a ``preflight_import()`` dictionary as human-readable diagnostic output."""
    lines = [
        "Preflight (read-only — no files modified or created):",
        f"  Mode:                {'sandbox' if report['sandbox_root'] else 'standard'}"
        + (" + --replace-existing" if report["replace_existing"] else ""),
        f"  Sandbox root:        {report['sandbox_root'] or '<none>'}",
        f"  Snapshot:            {report['snapshot_path']}",
        f"  Composer ID:         {report['composer_id'] or '<unknown>'}",
        f"  Target project:      {report['target_project_path']}",
        f"  Cursor User dir:     {report['cursor_user_dir'] or '<unresolved>'}",
        f"  Global DB:           {report['global_db'] or '<unresolved>'} (exists={report['global_db_exists']})",
        f"  Global backup dir:   {report['global_backup_dir'] or '<unresolved>'}",
        f"  Workspace dir:       {report['workspace_dir'] or '<none — standard mode would create new workspace>'}",
        f"  Workspace DB:        {report['workspace_db'] or '<none>'} (exists={report['workspace_db_exists']})",
        f"  Workspace metadata:  {report['workspace_metadata'] or '<none>'} (exists={report['workspace_metadata_exists']})",
        f"  Workspace backup dir:{' ' + report['workspace_backup_dir'] if report['workspace_backup_dir'] else ' <none>'}",
        f"  Projects dir:        {report['projects_dir'] or '<unresolved>'} (exists={report['projects_dir_exists']})",
        f"  Transcript dir:      {report['transcript_dir'] or '<none — transcript write skipped>'}",
        f"  Transcript file:     {report['transcript_file'] or '<none>'} (exists={report['transcript_file_exists']})",
        f"  Transcript backup:   {report['transcript_backup_dir'] or '<none>'}",
    ]
    if report["conflict_status"]:
        lines.append(
            f"  Conflict check:      {report['conflict_status']} ({report['conflict_reason']})"
        )
    if report["errors"]:
        lines.append("  Status:              FAILED")
        for err in report["errors"]:
            lines.append(f"    - {err}")
    else:
        lines.append("  Status:              OK")
    return "\n".join(lines)


_CONV_HEADER_CHUNK_SIZE = 256
_CONV_HEADER_DEFAULT_PAD_WIDTH = 6
# Safe fallback bubble type when an imported bubble record omits "type"
# (Cursor bubble types: 1 = user, 2 = assistant).
_DEFAULT_CONV_HEADER_TYPE = 2
_CONV_HEADER_OPTIONAL_FIELDS = (
    "serverBubbleId",
    "createdAt",
    "startedAtMs",
    "completedAtMs",
)


def _parse_bubble_timestamp_ms(value: Any) -> Optional[float]:
    """Parse a bubble timestamp (epoch ms int/float or ISO-8601 string) to float ms."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str) and value:
        try:
            iso = value[:-1] + "+00:00" if value.endswith("Z") else value
            return datetime.fromisoformat(iso).timestamp() * 1000.0
        except ValueError:
            return None
    return None


def _build_conv_header_from_bubble(bubble_id: str, bubble_data: Any) -> dict[str, Any]:
    """Conservatively construct a ``composerConvHeaders`` entry from a bubble record.

    Preserves ``bubbleId``, ``type`` (defaulting to ``_DEFAULT_CONV_HEADER_TYPE = 2``
    only when missing), and optional ``serverBubbleId``, ``createdAt``,
    ``startedAtMs``, and ``completedAtMs`` when present. Never invents derived UI
    metadata such as ``grouping`` or ``contentHeightHint``.
    """
    header: dict[str, Any] = {"bubbleId": bubble_id}
    if isinstance(bubble_data, dict):
        btype = bubble_data.get("type")
        header["type"] = btype if btype is not None else _DEFAULT_CONV_HEADER_TYPE
        for field in _CONV_HEADER_OPTIONAL_FIELDS:
            val = bubble_data.get(field)
            if val is not None:
                header[field] = val
    else:
        header["type"] = _DEFAULT_CONV_HEADER_TYPE
    return header


def _sync_composer_conv_headers(
    global_db_path: Path,
    composer_id: str,
    bubble_entries: dict[str, Any],
    composer_data: Optional[dict[str, Any]] = None,
    replace_existing: bool = False,
) -> tuple[int, int]:
    """Synchronize ``composerConvHeaders:{composer_id}:{chunk}`` chunks in global DB.

    - Preserves every existing header entry and all of its metadata verbatim.
      (Under ``replace_existing=True``, excludes entries whose ``bubbleId`` is
      no longer in ``bubble_entries`` because those stale bubbles were deleted.)
    - Identifies missing entries by ``bubbleId`` without duplicating existing ones.
    - Appends conservatively generated headers for missing bubbles in deterministic
      order (``fullConversationHeadersOnly`` position -> timestamp -> ``bubbleId``).
    - Rebuilds chunks in groups of 256 using the existing zero-padded chunk width
      (defaulting to 4 digits, e.g., ``0000``, ``0001``).
    - Removes obsolete trailing chunks strictly for ``composer_id`` in the same
      SQLite transaction as the chunk writes.
    - Idempotent: performs zero writes if existing chunks already match.

    Returns ``(added_count, deleted_chunk_count)``.
    """
    prefix = f"composerConvHeaders:{composer_id}:"
    cdb = db.CursorDB(global_db_path)
    try:
        existing_keys = cdb.list_keys(prefix, table="cursorDiskKV")
        if not existing_keys and not bubble_entries:
            return 0, 0

        numeric_chunks: list[tuple[int, str, str]] = []
        for key in existing_keys:
            suffix = key[len(prefix):]
            if suffix.isdigit():
                numeric_chunks.append((int(suffix), suffix, key))
        numeric_chunks.sort(key=lambda item: item[0])

        pad_width = max(
            (len(suffix) for _, suffix, _ in numeric_chunks),
            default=_CONV_HEADER_DEFAULT_PAD_WIDTH,
        )

        # Read existing chunks in chunk-index order and preserve entries + metadata
        existing_raw_by_key: dict[str, Any] = {}
        preserved_entries: list[Any] = []
        seen_bubble_ids: set[str] = set()
        for _, _, key in numeric_chunks:
            chunk_val = cdb.get_json(key, table="cursorDiskKV")
            existing_raw_by_key[key] = chunk_val
            if not isinstance(chunk_val, list):
                continue
            for entry in chunk_val:
                if isinstance(entry, dict) and isinstance(entry.get("bubbleId"), str) and entry["bubbleId"]:
                    bid = entry["bubbleId"]
                    if bid in seen_bubble_ids:
                        continue
                    if replace_existing and bid not in bubble_entries:
                        continue
                    seen_bubble_ids.add(bid)
                    preserved_entries.append(entry)
                elif not replace_existing:
                    preserved_entries.append(entry)

        # Build ordering hint from composerData.fullConversationHeadersOnly if present
        header_order: dict[str, int] = {}
        if isinstance(composer_data, dict):
            raw_headers = composer_data.get("fullConversationHeadersOnly")
            if isinstance(raw_headers, list):
                for idx, h in enumerate(raw_headers):
                    if isinstance(h, dict):
                        bid = h.get("bubbleId")
                        if isinstance(bid, str) and bid and bid not in header_order:
                            header_order[bid] = idx

        missing_ids = [bid for bid in bubble_entries if bid not in seen_bubble_ids]

        def _missing_sort_key(bid: str) -> tuple[int, int, int, float, str]:
            in_header_order = 0 if bid in header_order else 1
            header_idx = header_order.get(bid, 0)
            bdata = bubble_entries.get(bid)
            ts: Optional[float] = None
            if isinstance(bdata, dict):
                for ts_field in ("startedAtMs", "createdAt", "completedAtMs"):
                    ts = _parse_bubble_timestamp_ms(bdata.get(ts_field))
                    if ts is not None:
                        break
            has_ts = 0 if ts is not None else 1
            return (in_header_order, header_idx, has_ts, ts if ts is not None else 0.0, bid)

        missing_ids.sort(key=_missing_sort_key)
        new_entries = [
            _build_conv_header_from_bubble(bid, bubble_entries[bid])
            for bid in missing_ids
        ]

        all_headers = preserved_entries + new_entries

        # Rebuild chunks in groups of 256 using the detected zero-padded format
        new_chunks: list[tuple[str, list[Any]]] = []
        for chunk_idx, start in enumerate(range(0, len(all_headers), _CONV_HEADER_CHUNK_SIZE)):
            chunk_key = f"{prefix}{chunk_idx:0{pad_width}d}"
            new_chunks.append((chunk_key, all_headers[start:start + _CONV_HEADER_CHUNK_SIZE]))

        new_chunk_key_set = {k for k, _ in new_chunks}
        obsolete_keys = [k for k in existing_keys if k not in new_chunk_key_set]

        # Idempotency check: skip DB write if every chunk already matches and no obsolete chunks exist
        needs_write = bool(obsolete_keys)
        if not needs_write:
            for chunk_key, chunk_list in new_chunks:
                if existing_raw_by_key.get(chunk_key) != chunk_list:
                    needs_write = True
                    break

        if not needs_write:
            return 0, 0

        write_items = [
            (chunk_key, json.dumps(chunk_list, separators=(",", ":")))
            for chunk_key, chunk_list in new_chunks
        ]
        deleted_count = cdb.write_and_delete_batch(
            write_items, obsolete_keys, table="cursorDiskKV"
        )
        return len(new_entries), deleted_count
    finally:
        cdb.close()


def _install_native_conv_headers(
    global_db_path: Path,
    composer_id: str,
    conv_headers: list[Any],
) -> tuple[int, int]:
    """Install native ``composerConvHeaders:{composer_id}:{chunk}`` chunks verbatim.

    - Rewrites chunks of 256 using the existing zero-padded key width
      (defaulting to ``_CONV_HEADER_DEFAULT_PAD_WIDTH`` = 6 digits).
    - Deletes obsolete trailing chunks strictly for ``composer_id``.
    - In the same transaction (``write_and_delete_batch``), updates
      ``composerData:{composer_id}.headerLog`` with ``chunkSize``, ``chunkCount``,
      and ``count`` matching the installed chunks while keeping the exported
      ``generation`` value unchanged.
    - Idempotent and synthesizes no fields.

    Returns ``(written_header_count, deleted_chunk_count)``.
    """
    prefix = f"composerConvHeaders:{composer_id}:"
    composer_key = f"composerData:{composer_id}"
    cdb = db.CursorDB(global_db_path)
    try:
        existing_keys = cdb.list_keys(prefix, table="cursorDiskKV")
        numeric_chunks: list[tuple[int, str, str]] = []
        for key in existing_keys:
            suffix = key[len(prefix):]
            if suffix.isdigit():
                numeric_chunks.append((int(suffix), suffix, key))
        numeric_chunks.sort(key=lambda item: item[0])

        pad_width = max(
            (len(suffix) for _, suffix, _ in numeric_chunks),
            default=_CONV_HEADER_DEFAULT_PAD_WIDTH,
        )

        existing_raw_by_key: dict[str, Any] = {}
        for _, _, key in numeric_chunks:
            existing_raw_by_key[key] = cdb.get_json(key, table="cursorDiskKV")

        new_chunks: list[tuple[str, list[Any]]] = []
        for chunk_idx, start in enumerate(range(0, len(conv_headers), _CONV_HEADER_CHUNK_SIZE)):
            chunk_key = f"{prefix}{chunk_idx:0{pad_width}d}"
            new_chunks.append((chunk_key, conv_headers[start:start + _CONV_HEADER_CHUNK_SIZE]))

        new_chunk_key_set = {k for k, _ in new_chunks}
        obsolete_keys = [k for k in existing_keys if k not in new_chunk_key_set]

        chunks_changed = bool(obsolete_keys)
        if not chunks_changed:
            for chunk_key, chunk_list in new_chunks:
                if existing_raw_by_key.get(chunk_key) != chunk_list:
                    chunks_changed = True
                    break

        composer_data = cdb.get_json(composer_key, table="cursorDiskKV")
        header_log_changed = False
        updated_composer_data: Optional[dict[str, Any]] = None
        if isinstance(composer_data, dict):
            existing_header_log = composer_data.get("headerLog")
            new_header_log = dict(existing_header_log) if isinstance(existing_header_log, dict) else {}
            new_header_log["chunkSize"] = _CONV_HEADER_CHUNK_SIZE
            new_header_log["chunkCount"] = len(new_chunks)
            new_header_log["count"] = len(conv_headers)
            if existing_header_log != new_header_log:
                header_log_changed = True
                updated_composer_data = dict(composer_data)
                updated_composer_data["headerLog"] = new_header_log

        if not chunks_changed and not header_log_changed:
            return 0, 0

        write_items: list[tuple[str, str]] = [
            (chunk_key, json.dumps(chunk_list, separators=(",", ":")))
            for chunk_key, chunk_list in new_chunks
        ]
        if updated_composer_data is not None:
            write_items.append(
                (composer_key, json.dumps(updated_composer_data, separators=(",", ":")))
            )

        deleted_count = cdb.write_and_delete_batch(
            write_items, obsolete_keys, table="cursorDiskKV"
        )
        return len(conv_headers), deleted_count
    finally:
        cdb.close()


def import_snapshot(
    snapshot_path: Path,
    target_project_path: str,
    target_workspace_dir: Optional[Path] = None,
    skip_backup: bool = False,
    replace_existing: bool = False,
    reset_agent_store: Optional[bool] = None,
) -> bool:
    """Import a conversation snapshot into Cursor's databases.

    Args:
        snapshot_path: Path to the .json/.json.gz snapshot file.
        target_project_path: The project path on this machine.
        target_workspace_dir: Optional workspace directory to import into.
            If not provided, uses find_or_create_workspace() to find/create one.
        skip_backup: If True, skip creating DB backups (caller handles it).
        replace_existing: Explicit opt-in authoritative replacement mode.
            When False (default), normal strict conflict detection applies and
            diverged/ambiguous conversations are refused untouched.
            When True, atomically replaces all per-conversation keys for this
            composerId in a single transaction (preserving shared contentBlobs
            and agentBlobs), updates sidebar metadata in-place, and backs up
            any conflicting local transcript before replacing it.
        reset_agent_store: After a successful import, move Grok Build's own
            copy of this chat aside so the app rebuilds it from the import.
            None (default) = automatic: on when a Grok Build agent store
            exists on this machine. False disables it.

    Returns True on success (or safe no-op skip), False on validation error,
    conflict refusal, write failure, or verification failure.
    """
    if reset_agent_store is None:
        reset_agent_store = (
            paths.get_sandbox_root() is None and agent_store.get_store_root().exists()
        )

    # ── Step 0: Load, validate, and decode untrusted snapshot before any writes ─
    try:
        snapshot = read_snapshot_file(snapshot_path)
    except (json.JSONDecodeError, OSError, gzip.BadGzipFile) as e:
        print(f"Error reading snapshot: {e}", file=sys.stderr)
        return False

    valid, validation_err = content.validate_snapshot(snapshot)
    if not valid:
        print(f"Error: Invalid snapshot ({validation_err})", file=sys.stderr)
        return False

    decoded_agent_blobs, blob_err = content.decode_agent_blobs(snapshot.get("agentBlobs"))
    if blob_err is not None or decoded_agent_blobs is None:
        print(f"Error: Invalid agent blobs ({blob_err})", file=sys.stderr)
        return False

    composer_id: str = snapshot["composerId"]
    source_path = snapshot.get("sourceProjectPath") or ""
    target_path = os.path.normpath(target_project_path)

    composer_data: dict = snapshot["composerData"]
    content_blobs: dict = snapshot.get("contentBlobs") or {}
    message_contexts: dict = snapshot.get("messageContexts") or {}
    bubble_entries: dict = snapshot.get("bubbleEntries") or {}
    checkpoints: dict = snapshot.get("checkpoints") or {}
    transcript: Optional[str] = snapshot.get("transcript")

    # Empty-conversation guard: inspect bubbles, headers, and legacy conversationMap
    snap_summary = content.summarize_snapshot_content(snapshot)
    if not snap_summary.has_conversation_content:
        print(f"  Skipping empty conversation {composer_id[:12]}... (no bubbles or headers)")
        return True  # Not an error, just nothing to import

    # Determine destination workspace remote authority (None for local file:// workspaces)
    existing_target_ws = target_workspace_dir
    if existing_target_ws is None:
        existing_matches = paths.find_workspace_dirs_for_project(target_path)
        if existing_matches:
            existing_target_ws = existing_matches[0]
    if existing_target_ws is not None:
        paths.assert_path_in_sandbox(existing_target_ws, "workspace_dir")
        paths.assert_path_in_sandbox(existing_target_ws / "workspace.json", "workspace_metadata")
    target_remote_authority = _get_workspace_remote_authority(existing_target_ws)

    # Rewrite paths cleanly before conflict payload comparison and DB writes
    if source_path and source_path != target_path:
        print(f"  Rewriting paths: {source_path} -> {target_path}")
        composer_data = rewrite_paths(
            composer_data, source_path, target_path,
            target_remote_authority=target_remote_authority,
        )
        if bubble_entries:
            bubble_entries = {
                bid: rewrite_paths(
                    bdata, source_path, target_path,
                    target_remote_authority=target_remote_authority,
                )
                for bid, bdata in bubble_entries.items()
            }
        if checkpoints:
            checkpoints = {
                cp_id: rewrite_paths(
                    cp_data, source_path, target_path,
                    target_remote_authority=target_remote_authority,
                )
                for cp_id, cp_data in checkpoints.items()
            }
        if message_contexts:
            message_contexts = {
                mk: rewrite_paths(
                    ctx, source_path, target_path,
                    target_remote_authority=target_remote_authority,
                )
                for mk, ctx in message_contexts.items()
            }

    # ── Conflict check ──────────────────────────────────────────────
    global_db_path = paths.get_global_db_path()
    incoming_bubble_ids = set(bubble_entries.keys())
    incoming_header_ids = content.extract_header_ids(composer_data)
    conflict_diag = _check_conflict_detailed(
        global_db_path,
        composer_id,
        incoming_bubble_ids,
        incoming_header_ids,
        incoming_bubbles=bubble_entries if bubble_entries else None,
        incoming_composer_data=composer_data,
    )
    conflict = conflict_diag.status
    chat_name = composer_data.get("name") or "Untitled"
    source_label = snapshot.get("sourceHost") or snapshot.get("sourceMachine") or "remote"
    snap_count = snap_summary.primary_count
    snap_metric = snap_summary.primary_metric

    if not replace_existing:
        if conflict == "local_ahead":
            with db.CursorDB(global_db_path) as cdb:
                local_summary = content.summarize_local_content(cdb, composer_id)
            print(
                f"  Skipped: \"{chat_name}\" — local has {local_summary.primary_count} "
                f"{local_summary.primary_metric}, snapshot has {snap_count} {snap_metric} "
                f"(local is newer, nothing to import)"
            )
            return True

        if conflict == "identical":
            print(f"  Skipped: \"{chat_name}\" — already up to date ({snap_count} {snap_metric})")
            return True

        if conflict == "diverged":
            print(
                f"  Refused (diverged): \"{chat_name}\" — local and {source_label} have "
                f"divergent content or conflicting payloads for composer {composer_id[:12]}...",
                file=sys.stderr,
            )
            print(format_conflict_diagnostics(conflict_diag), file=sys.stderr)
            print(
                "  Local conversation was left untouched because partial ID remapping is unsafe.",
                file=sys.stderr,
            )
            return False

        if conflict == "ambiguous":
            print(
                f"  Refused (ambiguous): \"{chat_name}\" — cannot safely compare local and "
                f"incoming content for composer {composer_id[:12]}...; local data preserved.",
                file=sys.stderr,
            )
            print(format_conflict_diagnostics(conflict_diag), file=sys.stderr)
            return False

        if conflict == "new":
            print(f"  New chat: \"{chat_name}\" ({snap_count} {snap_metric} from {source_label})")

        if conflict == "incoming_newer":
            with db.CursorDB(global_db_path) as cdb:
                local_summary = content.summarize_local_content(cdb, composer_id)
            print(
                f"  Updating: \"{chat_name}\" — local has {local_summary.primary_count} "
                f"{local_summary.primary_metric}, snapshot has {snap_count} {snap_metric} "
                f"from {source_label}"
            )
    else:
        print(
            f"  Replacing (--replace-existing): \"{chat_name}\" "
            f"(prior status: {conflict}; {snap_count} {snap_metric} from {source_label})"
        )
        if conflict in ("diverged", "ambiguous"):
            print(format_conflict_diagnostics(conflict_diag), file=sys.stderr)

    # Resolve target workspace before writing so composerData.workspaceIdentifier
    # (when present on Cursor 3.32+/Grok Build) matches the destination workspace hash + URI.
    sandbox_root = paths.get_sandbox_root()
    if sandbox_root is not None:
        paths.assert_path_in_sandbox(global_db_path.parent, "global_backup_dir")
        paths.assert_path_in_sandbox(global_db_path, "global_db")
        for suffix in ("-wal", "-shm"):
            paths.assert_path_in_sandbox(
                global_db_path.parent / (global_db_path.name + suffix),
                f"global_db{suffix}",
            )
        if not global_db_path.exists() or not global_db_path.is_file():
            print(
                f"  ERROR: Sandbox global DB not found (or not a regular file) at '{global_db_path}'. "
                f"Refusing to create an empty database in sandbox mode.",
                file=sys.stderr,
            )
            return False

        if target_workspace_dir is not None:
            ws_dir = target_workspace_dir
        else:
            existing_ws = paths.find_workspace_dirs_for_project(target_path)
            if not existing_ws:
                print(
                    f"  ERROR: No existing sandbox workspace matches '{target_path}'. "
                    f"Sandbox mode never creates a new workspace; specify --workspace <hash>.",
                    file=sys.stderr,
                )
                return False
            ws_dir = existing_ws[0]

        paths.assert_path_in_sandbox(ws_dir, "workspace_dir")
        ws_meta = ws_dir / "workspace.json"
        ws_db = ws_dir / "state.vscdb"
        paths.assert_path_in_sandbox(ws_meta, "workspace_metadata")
        paths.assert_path_in_sandbox(ws_db, "workspace_db")
        for suffix in ("-wal", "-shm"):
            paths.assert_path_in_sandbox(
                ws_dir / (ws_db.name + suffix),
                f"workspace_db{suffix}",
            )
        if not ws_dir.exists() or not ws_dir.is_dir():
            print(
                f"  ERROR: Sandbox workspace directory not found at '{ws_dir}'.",
                file=sys.stderr,
            )
            return False
        if not ws_meta.exists() or not ws_meta.is_file():
            print(
                f"  ERROR: Sandbox workspace metadata not found (or not a regular file) at '{ws_meta}'.",
                file=sys.stderr,
            )
            return False
        if not ws_db.exists() or not ws_db.is_file():
            print(
                f"  ERROR: Sandbox workspace DB not found (or not a regular file) at '{ws_db}'.",
                file=sys.stderr,
            )
            return False
        # Pre-check transcript path containment if a transcript dir exists in sandbox
        sandbox_t_dir = paths.find_transcript_dir(target_path)
        if sandbox_t_dir is not None:
            paths.assert_path_in_sandbox(sandbox_t_dir, "transcript_dir")
            paths.assert_path_in_sandbox(sandbox_t_dir / f"{composer_id}.txt", "transcript_file")
    elif target_workspace_dir is not None:
        ws_dir = target_workspace_dir
    else:
        ws_dir = find_or_create_workspace(target_path)

    if isinstance(composer_data.get("workspaceIdentifier"), dict):
        composer_data = dict(composer_data)
        composer_data["workspaceIdentifier"] = _build_workspace_identifier(ws_dir)

    # Warn if referenced subagent conversations are missing from the target global DB
    referenced_subagents: list[str] = []
    for sub_key in ("subagentComposerIds", "subComposerIds"):
        sub_list = composer_data.get(sub_key)
        if isinstance(sub_list, list):
            for sid in sub_list:
                if isinstance(sid, str) and sid and sid not in referenced_subagents:
                    referenced_subagents.append(sid)
    if referenced_subagents and global_db_path.exists():
        with db.CursorDB(global_db_path) as check_cdb:
            missing_subagents = [
                sid for sid in referenced_subagents
                if check_cdb.get_json(f"composerData:{sid}") is None
            ]
        if missing_subagents:
            print(
                f"  Note: {len(missing_subagents)} referenced subagent conversation(s) "
                f"are not present in the target global DB (example: {missing_subagents[0][:16]}...)."
            )

    # ── Prepare complete global DB write plan before touching disk ──
    write_items: list[tuple[str, Any]] = [
        (f"composerData:{composer_id}", json.dumps(composer_data, separators=(",", ":"))),
    ]
    for h, v in content_blobs.items():
        write_items.append((f"composer.content.{h}", v))
    for msg_key, context in message_contexts.items():
        write_items.append(
            (f"messageRequestContext:{composer_id}:{msg_key}", json.dumps(context, separators=(",", ":")))
        )
    for bubble_id, bubble_data in bubble_entries.items():
        write_items.append(
            (f"bubbleId:{composer_id}:{bubble_id}", json.dumps(bubble_data, separators=(",", ":")))
        )
    for cp_id, cp_data in checkpoints.items():
        write_items.append(
            (f"checkpointId:{composer_id}:{cp_id}", json.dumps(cp_data, separators=(",", ":")))
        )
    for bid, raw_bytes in decoded_agent_blobs.items():
        write_items.append((f"agentKv:blob:{bid}", raw_bytes))

    if reset_agent_store and agent_store.is_daemon_running():
        print(
            "  Error: the Grok Build agent host is still running, so this chat was NOT "
            "imported. Quit Grok Build, run: pkill -f agent-host, then retry.",
            file=sys.stderr,
        )
        return False

    # ── Step 1: Backup global DB ────────────────────────────────────
    global_backup_path: Optional[Path] = None
    if not skip_backup and global_db_path.exists():
        global_backup_path = db.backup_db(global_db_path)
        print(f"  Backed up global DB to {global_backup_path.name}")

    # ── Step 2: Write all conversation data in a single transaction ─
    global_cdb = db.CursorDB(global_db_path)
    try:
        if replace_existing:
            global_cdb.replace_composer_records(composer_id, write_items, table="cursorDiskKV")
        else:
            global_cdb.write_batch(write_items, table="cursorDiskKV")
    except Exception as exc:
        print(f"  ERROR: Failed writing to global DB (transaction rolled back): {exc}", file=sys.stderr)
        return False
    finally:
        global_cdb.close()

    # ── Step 2b: Synchronize composerConvHeaders cache chunks ───────
    try:
        native_conv_headers = snapshot.get("convHeaders")
        if isinstance(native_conv_headers, list) and len(native_conv_headers) > 0:
            _install_native_conv_headers(
                global_db_path,
                composer_id,
                native_conv_headers,
            )
        else:
            _sync_composer_conv_headers(
                global_db_path,
                composer_id,
                bubble_entries,
                composer_data=composer_data,
                replace_existing=replace_existing,
            )
    except Exception as exc:
        print(
            f"  ERROR: Failed synchronizing composerConvHeaders cache (transaction rolled back): {exc}",
            file=sys.stderr,
        )
        if global_backup_path is not None:
            print(
                f"  Recovery: restore global DB backup from {global_backup_path}",
                file=sys.stderr,
            )
        return False

    # ── Step 3: Register conversation in workspace DB ───────────────
    ws_backup_path: Optional[Path] = None
    try:
        ws_db_path = ws_dir / "state.vscdb"

        if not skip_backup and ws_db_path.exists():
            ws_backup_path = db.backup_db(ws_db_path)
            print(f"  Backed up workspace DB to {ws_backup_path.name}")

        if not _register_in_workspace(
            composer_id, composer_data, ws_dir, replace_existing=replace_existing
        ):
            raise RuntimeError("Workspace registration returned False")
    except Exception as exc:
        print(
            f"  ERROR: Global DB was updated, but workspace registration failed: {exc}",
            file=sys.stderr,
        )
        if global_backup_path is not None:
            print(
                f"  Recovery: restore global DB backup from {global_backup_path}",
                file=sys.stderr,
            )
        if ws_backup_path is not None:
            print(
                f"  Recovery: restore workspace DB backup from {ws_backup_path}",
                file=sys.stderr,
            )
        return False

    # ── Step 4: Verify global DB writes ─────────────────────────────
    verify_cdb = db.CursorDB(global_db_path)
    try:
        written = verify_cdb.get_json(f"composerData:{composer_id}")
        if not isinstance(written, dict):
            print("  WARNING: composerData not found in global DB after write!", file=sys.stderr)
            return False

        written_bubble_keys = verify_cdb.list_keys(f"bubbleId:{composer_id}:")
        if replace_existing:
            if len(written_bubble_keys) != len(bubble_entries):
                print(
                    f"  WARNING: Expected exactly {len(bubble_entries)} bubble entries after replace, "
                    f"found {len(written_bubble_keys)}!",
                    file=sys.stderr,
                )
                return False
        elif bubble_entries and len(written_bubble_keys) < len(bubble_entries):
            print(
                f"  WARNING: Expected at least {len(bubble_entries)} bubble entries, "
                f"found {len(written_bubble_keys)}!",
                file=sys.stderr,
            )
            return False

        if bubble_entries:
            sample_key = next(iter(bubble_entries))
            sample = verify_cdb.get_json(f"bubbleId:{composer_id}:{sample_key}")
            if sample is None:
                print("  WARNING: bubble entries not found in global DB after write!", file=sys.stderr)
                return False

        written_cp_keys = verify_cdb.list_keys(f"checkpointId:{composer_id}:")
        if replace_existing:
            if len(written_cp_keys) != len(checkpoints):
                print(
                    f"  WARNING: Expected exactly {len(checkpoints)} checkpoints after replace, "
                    f"found {len(written_cp_keys)}!",
                    file=sys.stderr,
                )
                return False
        elif checkpoints and len(written_cp_keys) < len(checkpoints):
            print(
                f"  WARNING: Expected at least {len(checkpoints)} checkpoints, "
                f"found {len(written_cp_keys)}!",
                file=sys.stderr,
            )
            return False

        written_ctx_keys = verify_cdb.list_keys(f"messageRequestContext:{composer_id}:")
        if replace_existing:
            if len(written_ctx_keys) != len(message_contexts):
                print(
                    f"  WARNING: Expected exactly {len(message_contexts)} message contexts after replace, "
                    f"found {len(written_ctx_keys)}!",
                    file=sys.stderr,
                )
                return False
        elif message_contexts and len(written_ctx_keys) < len(message_contexts):
            print(
                f"  WARNING: Expected at least {len(message_contexts)} message contexts, "
                f"found {len(written_ctx_keys)}!",
                file=sys.stderr,
            )
            return False

        if content_blobs:
            sample_hash = next(iter(content_blobs))
            if verify_cdb.get_disk_kv(f"composer.content.{sample_hash}") is None:
                print("  WARNING: content blob not found in global DB after write!", file=sys.stderr)
                return False

        if decoded_agent_blobs:
            for bid, expected_bytes in decoded_agent_blobs.items():
                actual_bytes = verify_cdb.get_item_binary(
                    f"agentKv:blob:{bid}", table="cursorDiskKV"
                )
                if actual_bytes != expected_bytes:
                    print(
                        f"  WARNING: agent blob '{bid}' verification failed after write!",
                        file=sys.stderr,
                    )
                    return False

        final_summary = content.summarize_local_content(verify_cdb, composer_id, written)
    finally:
        verify_cdb.close()

    if reset_agent_store:
        moved = agent_store.reset_agent_store(global_db_path, composer_id)
        if moved:
            print(f"  Moved old agent store aside to {moved[0].parent}")
        else:
            print(f"  No old agent store found under {agent_store.get_store_root()}")

    # ── Step 5: Restore transcript if present and target dir exists ─
    transcript_ok, transcript_status = _restore_transcript(
        composer_id, transcript, target_path, replace_existing=replace_existing
    )
    if not transcript_ok:
        print(
            f"  ERROR: Database import succeeded, but transcript restore failed ({transcript_status}).",
            file=sys.stderr,
        )
        print(
            "  Existing transcript was preserved untouched; snapshot retains incoming transcript.",
            file=sys.stderr,
        )
        if global_backup_path is not None:
            print(f"  Recovery: global DB backup is at {global_backup_path}", file=sys.stderr)
        return False
    elif transcript_status == "unsupported_no_dir":
        print(
            "  Note: Snapshot contains a transcript, but no native transcript directory "
            "exists for this project; transcript preserved in snapshot only."
        )
    elif transcript_status.startswith("restored:"):
        print(f"  Restored transcript: {transcript_status[len('restored:'):]}")
    elif transcript_status.startswith("replaced:"):
        print(f"  Replaced transcript ({transcript_status})")

    final_name = composer_data.get("name") or chat_name
    detail = f"{final_summary.bubble_count} bubbles, {final_summary.header_count} headers"
    if replace_existing:
        print(f"  Replaced: \"{final_name}\" ({detail})")
    elif conflict == "new":
        print(f"  Imported: \"{final_name}\" ({detail})")
    elif conflict == "incoming_newer":
        print(f"  Updated: \"{final_name}\" → {detail}")
    else:
        print(f"  Done: \"{final_name}\" ({detail})")

    return True


def get_sync_status_for_snapshot(
    composer_id: str,
    snapshot_content_count: int,
    _cdb: "Optional[db.CursorDB]" = None,
) -> str:
    """Lightweight sync status check comparing local content count vs snapshot metadata.

    Uses ``summarize_local_content`` (preferring ``bubbleId`` entries over
    ``fullConversationHeadersOnly``) so bubble-only conversations are compared
    accurately without decompressing the snapshot.

    Note: Equal counts are only a heuristic for display; full imports always
    run content-based ID and payload conflict checks in ``_check_conflict()``.

    Pass an open CursorDB via _cdb to avoid re-copying the global DB.

    Returns one of:
      "not_local"     - conversation doesn't exist in local DB
      "up_to_date"    - same primary content count
      "local_ahead"   - local has higher content count than snapshot
      "behind"        - snapshot has higher content count than local
    """
    if _cdb is not None:
        local_data = _cdb.get_json(f"composerData:{composer_id}")
        local_summary = content.summarize_local_content(_cdb, composer_id, local_data)
    else:
        global_db_path = paths.get_global_db_path()
        if not global_db_path.exists():
            return "not_local"
        with db.CursorDB(global_db_path) as cdb:
            local_data = cdb.get_json(f"composerData:{composer_id}")
            local_summary = content.summarize_local_content(cdb, composer_id, local_data)

    if local_data is None and local_summary.bubble_count == 0:
        return "not_local"

    local_count = local_summary.primary_count

    if local_count == snapshot_content_count:
        return "up_to_date"
    elif local_count > snapshot_content_count:
        return "local_ahead"
    else:
        return "behind"


def get_push_status_for_conversation(
    composer_id: str,
    project_identifier: str,
    _cdb: "Optional[db.CursorDB]" = None,
) -> str:
    """Check whether a local conversation has been pushed and if the snapshot is current.

    Pass an open CursorDB via _cdb to avoid re-copying the global DB.

    Returns one of:
      "never_pushed"  - no snapshot exists for this conversation
      "up_to_date"    - snapshot matches local primary content count
      "local_ahead"   - local has higher content count than the snapshot
      "behind"        - snapshot has higher content count (pushed from elsewhere)
    """
    snapshots_dir = paths.get_snapshots_dir()
    project_dir = snapshots_dir / project_identifier
    if not project_dir.exists():
        return "never_pushed"

    meta_path = project_dir / f"{composer_id}.meta.json"
    snapshot_gz = project_dir / f"{composer_id}.json.gz"
    snapshot_json = project_dir / f"{composer_id}.json"

    if snapshot_gz.exists() or (project_dir / f"{composer_id}.json.gz.00").exists():
        meta = read_snapshot_meta(snapshot_gz)
    elif snapshot_json.exists():
        meta = read_snapshot_meta(snapshot_json)
    elif meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text())
        except (json.JSONDecodeError, OSError):
            return "never_pushed"
    else:
        return "never_pushed"

    snapshot_count = content.metadata_primary_count(meta)

    if _cdb is not None:
        local_data = _cdb.get_json(f"composerData:{composer_id}")
        local_summary = content.summarize_local_content(_cdb, composer_id, local_data)
    else:
        global_db_path = paths.get_global_db_path()
        if not global_db_path.exists():
            return "never_pushed"
        with db.CursorDB(global_db_path) as cdb:
            local_data = cdb.get_json(f"composerData:{composer_id}")
            local_summary = content.summarize_local_content(cdb, composer_id, local_data)

    if local_data is None and local_summary.bubble_count == 0:
        return "never_pushed"

    local_count = local_summary.primary_count

    if local_count == snapshot_count:
        return "up_to_date"
    elif local_count > snapshot_count:
        return "local_ahead"
    else:
        return "behind"


_SYNC_STATUS_LABELS = {
    "not_local": "new",
    "up_to_date": "synced",
    "local_ahead": "ahead",
    "behind": "behind",
    "never_pushed": "not pushed",
}


def format_sync_status(status: str) -> str:
    """Return a short human-readable label for a sync status."""
    return _SYNC_STATUS_LABELS.get(status, status)


def list_snapshot_projects(snapshots_dir: Optional[Path] = None) -> list[dict]:
    """List all project directories in the snapshots store.

    Returns list of dicts with: name, path, count, source_paths (set of
    sourceProjectPath values found in snapshots), sources (set of
    sourceMachine values).
    """
    if snapshots_dir is None:
        snapshots_dir = paths.get_snapshots_dir()

    if not snapshots_dir.exists():
        return []

    projects = []
    for project_dir in sorted(snapshots_dir.iterdir()):
        if not project_dir.is_dir():
            continue
        snapshot_files = list_snapshot_files(project_dir)
        if not snapshot_files:
            continue

        source_paths = set()
        source_machines = set()
        latest_export = None
        for sf in snapshot_files:
            meta = read_snapshot_meta(sf)
            sp = meta.get("sourceProjectPath", "")
            if sp:
                source_paths.add(sp)
            sm = meta.get("sourceMachine", "")
            if sm:
                source_machines.add(sm)
            exported_at = meta.get("exportedAt", "")
            if exported_at and (latest_export is None or exported_at > latest_export):
                latest_export = exported_at

        projects.append({
            "name": project_dir.name,
            "path": project_dir,
            "count": len(snapshot_files),
            "source_paths": source_paths,
            "sources": source_machines,
            "latest_export": latest_export,
        })

    return projects


def find_snapshot_dir_for_project(
    target_project_path: str,
    snapshots_dir: Optional[Path] = None,
) -> Optional[Path]:
    """Find the snapshot directory matching a project path.

    Tries in order:
    1. Exact match by project identifier (git remote URL based)
    2. Basename match (for SSH workspaces where git -C fails locally)
    3. Scan snapshot metadata for matching sourceProjectPath basenames

    Returns the snapshot directory path, or None.
    """
    if snapshots_dir is None:
        snapshots_dir = paths.get_snapshots_dir()

    # 1. Exact match by project identifier
    project_id = paths.get_project_identifier(target_project_path)
    exact = snapshots_dir / project_id
    if exact.exists() and list_snapshot_files(exact):
        return exact

    # 2. Basename match (covers SSH workspace push → local pull)
    basename = os.path.basename(os.path.normpath(target_project_path))
    basename_dir = snapshots_dir / basename
    if basename_dir.exists() and basename_dir != exact and list_snapshot_files(basename_dir):
        return basename_dir

    # 3. Scan snapshot dirs for matching source path basenames
    # This handles the case where the project was pushed from a different
    # machine with a different directory structure but same repo
    for project_dir in snapshots_dir.iterdir():
        if not project_dir.is_dir() or project_dir == exact or project_dir == basename_dir:
            continue
        # Check first snapshot file for a matching source path basename
        for sf in list_snapshot_files(project_dir):
            try:
                data = read_snapshot_file(sf)
                source_path = data.get("sourceProjectPath", "")
                if source_path and os.path.basename(os.path.normpath(source_path)) == basename:
                    return project_dir
            except (json.JSONDecodeError, OSError, gzip.BadGzipFile):
                pass
            break  # Only need to check one file per directory

    return None


def import_from_snapshot_dir(
    snapshot_dir: Path,
    target_project_path: str,
    force: bool = False,
    target_workspace_dir: Optional[Path] = None,
    replace_existing: bool = False,
) -> tuple[int, int]:
    """Import all snapshots from a specific snapshot directory.

    Args:
        snapshot_dir: Directory containing snapshot files.
        target_project_path: The project path on this machine.
        force: Suppress Cursor-running warning.
        target_workspace_dir: Optional workspace directory to import into.
        replace_existing: Explicit opt-in authoritative replacement mode.

    Returns (success_count, failure_count).
    """
    if paths.get_sandbox_root() is not None:
        raise paths.SandboxViolationError(
            "Sandboxed batch import (--all / import_from_snapshot_dir / import_all_snapshots) "
            "is not yet supported. Use --file / import_snapshot() with --sandbox-root."
        )
    if not force and is_cursor_running():
        print(
            "WARNING: Cursor is running. Close Cursor FIRST (Cmd+Q / quit),\n"
            "then import, then reopen Cursor. If you import while Cursor is\n"
            "running, Cursor will overwrite the sidebar registration on exit\n"
            "and the imported chats will disappear.\n"
            "Use --force to import anyway (not recommended).\n",
            file=sys.stderr,
        )
        return 0, 0

    snapshot_files = list_snapshot_files(snapshot_dir)
    if not snapshot_files:
        return 0, 0

    # Back up DBs once for the entire batch (global DB can be multi-GB)
    global_db_path = paths.get_global_db_path()
    if global_db_path.exists():
        backup_path = db.backup_db(global_db_path)
        print(f"Backed up global DB to {backup_path.name}")

    if target_workspace_dir is not None:
        ws_dir = target_workspace_dir
    else:
        ws_dir = find_or_create_workspace(os.path.normpath(target_project_path))
    ws_db_path = ws_dir / "state.vscdb"
    if ws_db_path.exists():
        backup_path = db.backup_db(ws_db_path)
        print(f"Backed up workspace DB to {backup_path.name}")

    success = 0
    failure = 0

    for sf in snapshot_files:
        print(f"Importing {sf.name}...")
        if import_snapshot(
            sf,
            target_project_path,
            ws_dir,
            skip_backup=True,
            replace_existing=replace_existing,
        ):
            success += 1
            print(f"  OK")
        else:
            failure += 1
            print(f"  FAILED")

    return success, failure


def import_all_snapshots(
    target_project_path: str,
    snapshots_dir: Optional[Path] = None,
    force: bool = False,
    target_workspace_dir: Optional[Path] = None,
    replace_existing: bool = False,
) -> tuple[int, int]:
    """Import all snapshots for a project.

    Args:
        target_project_path: The project path on this machine.
        snapshots_dir: Directory containing snapshot subdirectories.
        force: Suppress Cursor-running warning.
        target_workspace_dir: Optional workspace directory to import into.
        replace_existing: Explicit opt-in authoritative replacement mode.

    Returns (success_count, failure_count).
    """
    if paths.get_sandbox_root() is not None:
        raise paths.SandboxViolationError(
            "Sandboxed batch import (--all / import_from_snapshot_dir / import_all_snapshots) "
            "is not yet supported. Use --file / import_snapshot() with --sandbox-root."
        )
    if not force and is_cursor_running():
        print(
            "WARNING: Cursor is running. Close Cursor FIRST (Cmd+Q / quit),\n"
            "then import, then reopen Cursor. If you import while Cursor is\n"
            "running, Cursor will overwrite the sidebar registration on exit\n"
            "and the imported chats will disappear.\n"
            "Use --force to import anyway (not recommended).\n",
            file=sys.stderr,
        )
        return 0, 0

    if snapshots_dir is None:
        snapshots_dir = paths.get_snapshots_dir()

    project_snapshots = find_snapshot_dir_for_project(target_project_path, snapshots_dir)

    if not project_snapshots:
        project_id = paths.get_project_identifier(target_project_path)
        print(f"No snapshots found for project '{project_id}'", file=sys.stderr)
        print(f"Run 'cursaves snapshots' to see available snapshot projects.", file=sys.stderr)
        return 0, 0

    project_id = paths.get_project_identifier(target_project_path)
    if project_snapshots.name != project_id:
        print(
            f"Note: Matched snapshots at {project_snapshots.name}/ "
            f"(looked for {project_id})",
            file=sys.stderr,
        )

    return import_from_snapshot_dir(
        project_snapshots, target_project_path, force=force,
        target_workspace_dir=target_workspace_dir,
        replace_existing=replace_existing,
    )


# ── Local workspace copy ───────────────────────────────────────────────


def _build_composer_header_entry(composer_id: str, composer_data: dict) -> dict:
    """Build a composer header entry suitable for both allComposers and
    composer.composerHeaders."""
    return {
        "type": "head",
        "composerId": composer_id,
        "lastUpdatedAt": composer_data.get("lastUpdatedAt", composer_data.get("createdAt", 0)),
        "createdAt": composer_data.get("createdAt", 0),
        "unifiedMode": composer_data.get("unifiedMode", "agent"),
        "forceMode": composer_data.get("forceMode", ""),
        "hasUnreadMessages": False,
        "totalLinesAdded": composer_data.get("totalLinesAdded", 0),
        "totalLinesRemoved": composer_data.get("totalLinesRemoved", 0),
        "filesChangedCount": composer_data.get("filesChangedCount", 0),
        "subtitle": composer_data.get("subtitle", ""),
        "isArchived": False,
        "isDraft": False,
        "isWorktree": False,
        "isSpec": False,
        "isBestOfNSubcomposer": False,
        "numSubComposers": len(composer_data.get("subComposerIds", [])),
        "referencedPlans": [],
        "name": composer_data.get("name", "Imported conversation"),
    }


def _build_workspace_identifier(ws_dir: Path) -> dict:
    """Build a workspaceIdentifier dict from a workspace directory.

    Reads workspace.json to get the folder URI and constructs the
    identifier format used by Cursor 3.0's composer.composerHeaders.
    """
    import json as _json
    ws_json = ws_dir / "workspace.json"
    ws_hash = ws_dir.name
    if not ws_json.exists():
        return {"id": ws_hash}

    try:
        data = _json.loads(ws_json.read_text())
    except Exception:
        return {"id": ws_hash}

    folder_uri = data.get("folder", data.get("workspace", ""))
    if not folder_uri:
        return {"id": ws_hash}

    uri_obj: dict = {"$mid": 1}
    if folder_uri.startswith("file://"):
        fs_path = folder_uri[len("file://"):].replace("%20", " ")
        uri_obj["fsPath"] = fs_path
        uri_obj["path"] = fs_path
        uri_obj["external"] = folder_uri
        uri_obj["scheme"] = "file"
    elif folder_uri.startswith("vscode-remote://"):
        parts = folder_uri.split("/", 3)
        authority = parts[2] if len(parts) > 2 else ""
        fs_path = "/" + parts[3] if len(parts) > 3 else "/"
        uri_obj["fsPath"] = fs_path
        uri_obj["path"] = fs_path
        uri_obj["external"] = folder_uri
        uri_obj["scheme"] = "vscode-remote"
        uri_obj["authority"] = authority
    else:
        return {"id": ws_hash}

    return {"id": ws_hash, "uri": uri_obj}


def _register_in_global_headers(
    composer_id: str,
    composer_data: dict,
    ws_dir: Path,
    replace_existing: bool = False,
) -> None:
    """Register a conversation in the global composer.composerHeaders index.

    This is the Cursor 3.0+ central index that maps chats to workspaces.
    Safe to call on any Cursor version — creates the index if absent.
    When ``replace_existing=True``, refreshes an existing entry in-place
    with updated metadata and destination ``workspaceIdentifier``.
    """
    global_db_path = paths.get_global_db_path()
    global_cdb = db.CursorDB(global_db_path)
    try:
        headers = global_cdb.get_json("composer.composerHeaders", table="ItemTable")
        if headers is None:
            headers = {"allComposers": []}

        all_composers = headers.get("allComposers", [])
        existing_idx = next(
            (i for i, c in enumerate(all_composers) if c.get("composerId") == composer_id),
            None,
        )

        if existing_idx is None:
            entry = _build_composer_header_entry(composer_id, composer_data)
            entry["workspaceIdentifier"] = _build_workspace_identifier(ws_dir)
            all_composers.append(entry)
            headers["allComposers"] = all_composers
            global_cdb.write_json("composer.composerHeaders", headers, table="ItemTable")
            paths.invalidate_headers_cache()
        elif replace_existing:
            entry = _build_composer_header_entry(composer_id, composer_data)
            entry["workspaceIdentifier"] = _build_workspace_identifier(ws_dir)
            all_composers[existing_idx] = entry
            headers["allComposers"] = all_composers
            global_cdb.write_json("composer.composerHeaders", headers, table="ItemTable")
            paths.invalidate_headers_cache()
    finally:
        global_cdb.close()


def _register_in_workspace(
    composer_id: str,
    composer_data: dict,
    ws_dir: Path,
    replace_existing: bool = False,
) -> bool:
    """Register a conversation in a workspace's sidebar.

    The conversation data must already exist in the global DB.
    Handles both Cursor 2.x (allComposers) and 3.0+ schemas.

    For Cursor 3.0+, writes to the global composer.composerHeaders
    index (the authoritative source) and the workspace's
    selectedComposerIds. When ``replace_existing=True``, refreshes
    existing header entries in-place.
    """
    ws_db_path = ws_dir / "state.vscdb"
    ws_cdb = db.CursorDB(ws_db_path)
    try:
        existing = ws_cdb.get_json("composer.composerData", table="ItemTable")
        if existing is None:
            existing = {"selectedComposerIds": []}

        is_migrated = "allComposers" not in existing

        if not is_migrated:
            # Cursor 2.x: write or replace in allComposers
            all_composers = existing.get("allComposers", [])
            existing_idx = next(
                (i for i, c in enumerate(all_composers) if c.get("composerId") == composer_id),
                None,
            )

            if existing_idx is None:
                entry = _build_composer_header_entry(composer_id, composer_data)
                all_composers.append(entry)
                existing["allComposers"] = all_composers
            elif replace_existing:
                entry = _build_composer_header_entry(composer_id, composer_data)
                all_composers[existing_idx] = entry
                existing["allComposers"] = all_composers

        # Both schemas: add to selectedComposerIds
        selected = existing.get("selectedComposerIds", [])
        if composer_id not in selected:
            selected.append(composer_id)
            existing["selectedComposerIds"] = selected

        if "lastFocusedComposerIds" in existing:
            focused = existing["lastFocusedComposerIds"]
            if composer_id not in focused:
                focused.append(composer_id)

        existing.setdefault("hasMigratedComposerData", True)
        existing.setdefault("hasMigratedMultipleComposers", True)

        ws_cdb.write_json("composer.composerData", existing, table="ItemTable")

        # Cursor 3.0+: register in the global headers index
        if is_migrated:
            _register_in_global_headers(
                composer_id, composer_data, ws_dir, replace_existing=replace_existing
            )

        return True
    finally:
        ws_cdb.close()


def copy_between_workspaces(
    composer_ids: list[str],
    source_ws_dir: Path,
    target_ws_dir: Path,
    source_path: str,
    target_path: str,
    force: bool = False,
) -> tuple[int, int]:
    """Deep copy conversations between workspaces on the same machine.

    Creates independent copies with new composerIds and rewrites file
    paths from source to target workspace.

    Returns (success_count, failure_count).
    """
    if not force and is_cursor_running():
        print(
            "WARNING: Cursor is running. Close Cursor FIRST (Cmd+Q / quit),\n"
            "then run this command, then reopen Cursor.\n"
            "Use --force to override (not recommended).\n",
            file=sys.stderr,
        )
        return 0, 0

    global_db_path = paths.get_global_db_path()
    source_norm = os.path.normpath(source_path)
    target_norm = os.path.normpath(target_path)
    needs_rewrite = source_norm != target_norm
    success = 0
    failure = 0

    # Read target workspace's existing chats for conflict detection
    target_db_path = target_ws_dir / "state.vscdb"
    target_names = {}
    if target_db_path.exists():
        target_ids = paths.get_workspace_composer_ids(target_db_path)
        if target_ids:
            with db.CursorDB(paths.get_global_db_path()) as gcdb:
                for cid in target_ids:
                    cd = gcdb.get_json(f"composerData:{cid}")
                    if cd:
                        target_names[cid] = cd.get("name", "Untitled")

    # Read source data and write copies
    read_cdb = db.CursorDB(global_db_path)
    write_cdb = db.CursorDB(global_db_path)
    try:
        for old_id in composer_ids:
            composer_data = read_cdb.get_json(f"composerData:{old_id}")
            if not composer_data:
                print(f"  {old_id[:12]}... not found in global DB", file=sys.stderr)
                failure += 1
                continue

            name = composer_data.get("name", "Untitled")

            # Check for same-name conflict in target
            existing_same_name = [n for n in target_names.values() if n == name]
            if existing_same_name:
                print(f"  Note: target already has a chat named \"{name}\"")

            # Deep copy: new ID, rewrite paths, duplicate all data
            new_id = str(uuid.uuid4())

            # Copy and transform composerData
            new_data = json.loads(json.dumps(composer_data))
            new_data["composerId"] = new_id
            if needs_rewrite:
                new_data = rewrite_paths(new_data, source_norm, target_norm)
            write_cdb.write_json(f"composerData:{new_id}", new_data)

            # Copy bubble entries
            bubble_keys = read_cdb.list_keys(f"bubbleId:{old_id}:")
            if bubble_keys:
                bubble_items = []
                for key in bubble_keys:
                    bubble_id = key[len(f"bubbleId:{old_id}:"):]
                    val = read_cdb.get_json(key)
                    if val:
                        if needs_rewrite:
                            val = rewrite_paths(val, source_norm, target_norm)
                        bubble_items.append((f"bubbleId:{new_id}:{bubble_id}", val))
                if bubble_items:
                    write_cdb.write_json_batch(bubble_items)

            # Copy message contexts
            ctx_keys = read_cdb.list_keys(f"messageRequestContext:{old_id}:")
            if ctx_keys:
                ctx_items = []
                for key in ctx_keys:
                    msg_key = key[len(f"messageRequestContext:{old_id}:"):]
                    val = read_cdb.get_json(key)
                    if val:
                        ctx_items.append((f"messageRequestContext:{new_id}:{msg_key}", val))
                if ctx_items:
                    write_cdb.write_json_batch(ctx_items)

            # Copy checkpoint data
            cp_keys = read_cdb.list_keys(f"checkpointId:{old_id}:")
            if cp_keys:
                cp_items = []
                for key in cp_keys:
                    cp_id = key[len(f"checkpointId:{old_id}:"):]
                    val = read_cdb.get_json(key)
                    if val:
                        if needs_rewrite:
                            val = rewrite_paths(val, source_norm, target_norm)
                        cp_items.append((f"checkpointId:{new_id}:{cp_id}", val))
                if cp_items:
                    write_cdb.write_json_batch(cp_items)

            # Register in target workspace
            if _register_in_workspace(new_id, new_data, target_ws_dir):
                if needs_rewrite:
                    print(f"  Copied: {name} (paths rewritten)")
                else:
                    print(f"  Copied: {name}")
                target_names[new_id] = name
                success += 1
            else:
                print(f"  Failed: {name}", file=sys.stderr)
                failure += 1
    finally:
        read_cdb.close()
        write_cdb.close()

    return success, failure


# ── Blob repair ──────────────────────────────────────────────────────────


def repair_missing_blobs(verbose: bool = False) -> tuple[int, int]:
    """Scan all conversations for missing agentKv blobs and backfill from snapshots.

    Returns (conversations_repaired, blobs_restored).
    """
    import base64
    from .export import _extract_agent_blob_ids

    global_db_path = paths.get_global_db_path()
    if not global_db_path.exists():
        return 0, 0

    snapshots_dir = paths.get_snapshots_dir()
    if not snapshots_dir.exists():
        return 0, 0

    # Phase 1: Find conversations with missing blobs
    missing_map: dict[str, set[str]] = {}  # composerId -> set of missing blob hex IDs

    with db.CursorDB(global_db_path) as cdb:
        all_keys = cdb.list_keys("composerData:")
        for key in all_keys:
            cd = cdb.get_json(key)
            if not cd:
                continue
            refs = _extract_agent_blob_ids(cd)
            if not refs:
                continue

            missing = set()
            for bid in refs:
                val = cdb.get_item_binary(f"agentKv:blob:{bid}", table="cursorDiskKV")
                if val is None:
                    missing.add(bid)

            if missing:
                cid = key.split(":", 1)[1]
                missing_map[cid] = missing

    if not missing_map:
        if verbose:
            print("  No conversations with missing blobs.")
        return 0, 0

    all_missing_ids = set()
    for s in missing_map.values():
        all_missing_ids |= s

    if verbose:
        print(f"  {len(missing_map)} conversation(s) with {len(all_missing_ids)} unique missing blob(s)")

    # Phase 2: Scan snapshots that contain agentBlobs (version >= 3).
    # Only decompress snapshots that might contain the missing blobs.
    restored_blobs: dict[str, bytes] = {}

    for project_dir in snapshots_dir.iterdir():
        if not project_dir.is_dir():
            continue
        for sf in list_snapshot_files(project_dir):
            if not all_missing_ids - set(restored_blobs.keys()):
                break

            meta = read_snapshot_meta(sf)
            if meta.get("version", 1) < 3:
                continue

            if verbose:
                print(f"  Scanning: {sf.name}")

            try:
                snap = read_snapshot_file(sf)
            except Exception:
                continue

            snap_blobs = snap.get("agentBlobs", {})
            if not snap_blobs:
                continue

            found_any = False
            for bid, b64val in snap_blobs.items():
                if bid in all_missing_ids and bid not in restored_blobs:
                    try:
                        restored_blobs[bid] = base64.b64decode(b64val)
                        found_any = True
                    except Exception:
                        pass

            if found_any and verbose:
                count = sum(1 for b in snap_blobs if b in all_missing_ids)
                print(f"    Found {count} matching blob(s)")

        if not all_missing_ids - set(restored_blobs.keys()):
            break

    if not restored_blobs:
        if verbose:
            still_missing = len(all_missing_ids)
            print(f"  No matching blobs found in snapshots ({still_missing} still missing)")
        return 0, 0

    # Phase 3: Write restored blobs to the global DB
    backup_path = db.backup_db(global_db_path)
    if verbose:
        print(f"  Backed up global DB to {backup_path.name}")

    with db.CursorDB(global_db_path) as cdb:
        cdb.write_batch([
            (f"agentKv:blob:{bid}", val)
            for bid, val in restored_blobs.items()
        ])

    conversations_fixed = 0
    for cid, missing in missing_map.items():
        if missing & set(restored_blobs.keys()):
            conversations_fixed += 1

    remaining = len(all_missing_ids) - len(restored_blobs)
    if verbose and remaining > 0:
        print(f"  {remaining} blob(s) not found in any snapshot (from conversations not yet pushed)")

    return conversations_fixed, len(restored_blobs)


# ── Doctor: audit and recover orphaned chats ─────────────────────────


def doctor_audit() -> dict:
    """Audit all chats in the global DB against workspace registrations.

    Returns a dict with:
      storage: dict with size info
      total: total composerData entries
      registered: count registered in at least one workspace
      orphaned: list of dicts for orphaned chats with content
      empty: count of empty/stub chats
      workspaces: list of workspace summary dicts
    """
    global_db_path = paths.get_global_db_path()
    ws_storage = paths.get_workspace_storage_dir()

    # --- Storage info ---
    storage = {}
    gdb_stat = global_db_path.stat()
    storage["global_db_mb"] = gdb_stat.st_size / (1024 * 1024)
    wal_path = global_db_path.parent / (global_db_path.name + "-wal")
    if wal_path.exists():
        storage["wal_mb"] = wal_path.stat().st_size / (1024 * 1024)
    ws_total = sum(
        f.stat().st_size for f in ws_storage.rglob("*") if f.is_file()
    ) if ws_storage.exists() else 0
    storage["workspace_storage_mb"] = ws_total / (1024 * 1024)

    # --- Build registration map from all workspaces ---
    # Supports both Cursor 2.x (allComposers) and 3.0+ (selectedComposerIds
    # + composerChatViewPane) schemas.
    registered_ids: dict[str, list[dict]] = {}  # composerId -> [workspace info]
    workspace_summaries = []

    all_ws = paths.list_all_workspaces()
    for ws in all_ws:
        ws_db_path = ws["workspace_dir"] / "state.vscdb"
        if not ws_db_path.exists():
            continue

        ws_composer_ids = paths.get_workspace_composer_ids(ws_db_path)
        if not ws_composer_ids:
            continue

        ws_label = os.path.basename(ws["path"])
        if ws["host"]:
            ws_label += f" ({ws['host']})"

        workspace_summaries.append({
            "label": ws_label,
            "path": ws["path"],
            "host": ws.get("host"),
            "workspace_dir": ws["workspace_dir"],
            "chat_count": len(ws_composer_ids),
        })

        for cid in ws_composer_ids:
            if cid not in registered_ids:
                registered_ids[cid] = []
            registered_ids[cid].append({
                "label": ws_label,
                "workspace_dir": ws["workspace_dir"],
            })

    # --- Build workspace-by-path map for orphan matching ---
    ws_by_path: dict[str, list[dict]] = {}
    for ws in all_ws:
        p = ws["path"]
        if p not in ws_by_path:
            ws_by_path[p] = []
        ws_by_path[p].append(ws)

    # --- Scan global DB ---
    orphaned = []
    registered_count = 0
    empty_count = 0

    with db.CursorDB(global_db_path) as cdb:
        all_keys = cdb.list_keys("composerData:")
        for key in all_keys:
            cid = key.split(":", 1)[1]
            cd = cdb.get_json(key)
            if not cd:
                continue

            name = cd.get("name") or ""
            summary = content.summarize_local_content(cdb, cid, cd)

            if cid in registered_ids:
                registered_count += 1
            elif not summary.has_conversation_content and not name:
                empty_count += 1
            else:
                best_ws = _find_best_workspace(cid, cd, cdb, ws_by_path)
                ws_label = None
                if best_ws:
                    ws_label = os.path.basename(best_ws["path"])
                    if best_ws.get("host"):
                        ws_label += f" ({best_ws['host']})"

                orphaned.append({
                    "composerId": cid,
                    "name": name or "Untitled",
                    "bubbleCount": summary.bubble_count,
                    "headerCount": summary.header_count,
                    "messageCount": summary.primary_count,
                    "metric": summary.primary_metric,
                    "createdAt": cd.get("createdAt", 0),
                    "lastUpdatedAt": cd.get("lastUpdatedAt", 0),
                    "likelyWorkspace": ws_label,
                })

    orphaned.sort(key=lambda x: x["messageCount"], reverse=True)

    return {
        "storage": storage,
        "total": len(all_keys),
        "registered": registered_count,
        "orphaned": orphaned,
        "empty": empty_count,
        "workspaces": workspace_summaries,
    }


def doctor_recover(
    composer_ids: Optional[list[str]] = None,
    force: bool = False,
) -> tuple[int, int]:
    """Re-register orphaned chats in the most appropriate workspace.

    For each orphaned chat, finds the best workspace by scanning all
    workspaces for matching project paths (using bubble entry file
    references and composerData context).

    Args:
        composer_ids: Specific IDs to recover, or None for all orphaned.
        force: Skip the Cursor-running check.

    Returns (recovered, failed).
    """
    if not force and is_cursor_running():
        print(
            "WARNING: Cursor is running. Close Cursor FIRST (Cmd+Q / quit),\n"
            "then run this command, then reopen Cursor.\n"
            "Use --force to override (not recommended).\n",
            file=sys.stderr,
        )
        return 0, 0

    global_db_path = paths.get_global_db_path()
    all_ws = paths.list_all_workspaces()

    # Build map: workspace path -> best workspace dir (newest first, already sorted)
    ws_by_path: dict[str, list[dict]] = {}
    for ws in all_ws:
        p = ws["path"]
        if p not in ws_by_path:
            ws_by_path[p] = []
        ws_by_path[p].append(ws)

    # Get the audit to find orphaned chats
    audit = doctor_audit()
    orphaned = audit["orphaned"]
    if composer_ids:
        orphaned = [o for o in orphaned if o["composerId"] in composer_ids]

    if not orphaned:
        print("No orphaned chats to recover.")
        return 0, 0

    recovered = 0
    failed = 0

    with db.CursorDB(global_db_path) as cdb:
        for chat in orphaned:
            cid = chat["composerId"]
            cd = cdb.get_json(f"composerData:{cid}")
            if not cd:
                failed += 1
                continue

            name = chat["name"]
            target_ws = _find_best_workspace(cid, cd, cdb, ws_by_path)

            if not target_ws:
                print(f"  No workspace found for: \"{name}\" ({cid[:12]}...)")
                failed += 1
                continue

            ws_dir = target_ws["workspace_dir"]
            ws_label = os.path.basename(target_ws["path"])
            if target_ws.get("host"):
                ws_label += f" ({target_ws['host']})"

            if _register_in_workspace(cid, cd, ws_dir):
                print(f"  Recovered: \"{name}\" → {ws_label}")
                recovered += 1
            else:
                print(f"  Failed: \"{name}\"")
                failed += 1

    return recovered, failed


def _find_best_workspace(
    composer_id: str,
    composer_data: dict,
    cdb: "db.CursorDB",
    ws_by_path: dict[str, list[dict]],
) -> Optional[dict]:
    """Find the best workspace to register an orphaned chat in.

    Strategy:
    1. Check bubble entries for file paths that match a workspace
    2. Check composerData context for workspace path hints
    3. Check selectedComposerIds in workspace DBs (ghost references)
    """
    # Strategy 1: scan a few bubble entries for file paths
    bubble_keys = cdb.list_keys(f"bubbleId:{composer_id}:")
    file_paths_seen: dict[str, int] = {}  # workspace path -> count

    for key in bubble_keys[:20]:
        val = cdb.get_item(key, table="cursorDiskKV")
        if not val:
            continue
        for ws_path in ws_by_path:
            if ws_path in val and len(ws_path) > 5:
                file_paths_seen[ws_path] = file_paths_seen.get(ws_path, 0) + 1

    if file_paths_seen:
        best_path = max(file_paths_seen, key=file_paths_seen.get)
        return ws_by_path[best_path][0]

    # Strategy 2: check composerData for path references
    cd_str = json.dumps(composer_data)
    for ws_path in ws_by_path:
        if ws_path in cd_str and len(ws_path) > 5:
            return ws_by_path[ws_path][0]

    # Strategy 3: check workspace DBs for ghost selectedComposerIds
    for ws_path, ws_list in ws_by_path.items():
        for ws in ws_list:
            ws_db_path = ws["workspace_dir"] / "state.vscdb"
            if not ws_db_path.exists():
                continue
            try:
                with db.CursorDB(ws_db_path) as ws_cdb:
                    data = ws_cdb.get_json("composer.composerData", table="ItemTable")
                    if data:
                        selected = data.get("selectedComposerIds", [])
                        if composer_id in selected:
                            return ws
            except Exception:
                continue

    return None


# ── Migration ─────────────────────────────────────────────────────────


def migrate_to_global_headers(
    dry_run: bool = False,
    force: bool = False,
) -> tuple[int, int]:
    """Migrate old chats into the Cursor 3.0 global composer.composerHeaders index.

    Scans all workspaces for chats that exist in the old format (allComposers,
    pane entries, selectedComposerIds) but are missing from the central
    composer.composerHeaders index. Adds them with the correct
    workspaceIdentifier so Cursor 3.0 can discover them natively.

    Args:
        dry_run: If True, only report what would be migrated without writing.
        force: Skip the Cursor-running check.

    Returns (migrated_count, already_present_count).
    """
    if not dry_run and not force and is_cursor_running():
        print(
            "WARNING: Cursor is running. Close Cursor FIRST (Cmd+Q / quit),\n"
            "then run this command, then reopen Cursor.\n"
            "Use --force to override (not recommended).\n",
            file=sys.stderr,
        )
        return 0, 0

    global_db_path = paths.get_global_db_path()
    if not global_db_path.exists():
        print("Global DB not found.", file=sys.stderr)
        return 0, 0

    # Read the current global headers
    global_cdb = db.CursorDB(global_db_path)
    try:
        headers = global_cdb.get_json("composer.composerHeaders", table="ItemTable")
    finally:
        global_cdb.close()
    if headers is None:
        headers = {"allComposers": []}

    existing_ids = {
        c.get("composerId") for c in headers.get("allComposers", [])
    }

    # Scan all workspaces for chats not in the global index
    all_ws = paths.list_all_workspaces()
    to_migrate: list[tuple] = []  # (entry_or_None, cid, ws_dir, ws_identifier)
    already_present = 0

    for ws in all_ws:
        ws_dir = ws["workspace_dir"]
        ws_db_path = ws_dir / "state.vscdb"
        if not ws_db_path.exists():
            continue

        local_ids: set[str] = set()
        local_metadata: dict[str, dict] = {}

        try:
            with db.CursorDB(ws_db_path) as cdb:
                data = cdb.get_json("composer.composerData", table="ItemTable")
                if not data:
                    continue

                for c in data.get("allComposers", []):
                    cid = c.get("composerId")
                    if cid:
                        local_ids.add(cid)
                        local_metadata[cid] = c

                for cid in data.get("selectedComposerIds", []):
                    if cid:
                        local_ids.add(cid)
                for cid in data.get("lastFocusedComposerIds", []):
                    if cid:
                        local_ids.add(cid)

                for key in cdb.list_keys(
                    "workbench.panel.composerChatViewPane.", table="ItemTable"
                ):
                    pane = cdb.get_json(key, table="ItemTable")
                    if isinstance(pane, dict):
                        for view_key in pane:
                            if ".view." in view_key:
                                cid = view_key.rsplit(".", 1)[-1]
                                if cid:
                                    local_ids.add(cid)
        except Exception:
            continue

        ws_identifier = _build_workspace_identifier(ws_dir)
        for cid in local_ids:
            if cid in existing_ids:
                already_present += 1
                continue

            entry = None
            if cid in local_metadata:
                entry = _build_composer_header_entry(cid, local_metadata[cid])

            to_migrate.append((entry, cid, ws_dir, ws_identifier))
            existing_ids.add(cid)

    if not to_migrate:
        print(f"All chats already in global index ({already_present} checked).")
        return 0, already_present

    # Fetch metadata from global DB for entries that need it, skip empty stubs
    final_entries: list[dict] = []
    with db.CursorDB(global_db_path) as read_cdb:
        for entry, cid, ws_dir, ws_identifier in to_migrate:
            if entry is None:
                cd = read_cdb.get_json(f"composerData:{cid}")
                if not cd:
                    continue
                summary = content.summarize_local_content(read_cdb, cid, cd)
                if not summary.has_conversation_content and not cd.get("name"):
                    continue
                entry = _build_composer_header_entry(cid, cd)

            entry["workspaceIdentifier"] = ws_identifier

            ws_label = os.path.basename(
                ws_identifier.get("uri", {}).get("fsPath", ws_dir.name)
            )
            name = entry.get("name", "")[:40] or "(unnamed)"

            if dry_run:
                print(f"  Would migrate: {cid[:12]}... \"{name}\" → {ws_label}")

            final_entries.append(entry)

    if not final_entries:
        print(f"No chats to migrate ({already_present} already present).")
        return 0, already_present

    if dry_run:
        print(f"\n{len(final_entries)} chat(s) would be migrated "
              f"({already_present} already present).")
        return len(final_entries), already_present

    backup_path = db.backup_db(global_db_path)
    print(f"Backed up global DB to {backup_path.name}")

    headers["allComposers"].extend(final_entries)
    write_cdb = db.CursorDB(global_db_path)
    try:
        write_cdb.write_json("composer.composerHeaders", headers, table="ItemTable")
    finally:
        write_cdb.close()
    paths.invalidate_headers_cache()

    print(f"Migrated {len(final_entries)} chat(s) to global index.")
    print("Restart Cursor to see them in the sidebar.")
    return len(final_entries), already_present


# ── Purge ─────────────────────────────────────────────────────────────


def list_all_chats_with_sizes() -> list[dict]:
    """List every chat in Cursor's global DB with approximate size info.

    Returns a list of dicts with:
      composerId, name, messageCount, keyCount, workspace_label, workspace_dir
    Sorted by keyCount descending (largest first).
    """
    global_db_path = paths.get_global_db_path()
    if not global_db_path.exists():
        return []

    # Build workspace mapping from global headers + old allComposers
    headers_map = paths._build_global_headers_map()
    ws_by_hash: dict[str, dict] = {}
    for ws in paths.list_all_workspaces():
        ws_by_hash[ws["workspace_dir"].name] = ws

    # Map composerId -> workspace label using global headers
    cid_to_ws: dict[str, str] = {}
    cid_to_ws_dir: dict[str, str] = {}
    for ws_hash, entries in headers_map.items():
        ws = ws_by_hash.get(ws_hash)
        if ws:
            label = os.path.basename(ws["path"])
            host = ws.get("host")
            if host:
                label += f" ({host})"
        else:
            label = ws_hash[:12]
        for e in entries:
            cid = e.get("composerId", "")
            cid_to_ws[cid] = label
            if ws:
                cid_to_ws_dir[cid] = str(ws["workspace_dir"])

    # Also build from old allComposers in workspace DBs
    for ws in ws_by_hash.values():
        ws_db = ws["workspace_dir"] / "state.vscdb"
        if not ws_db.exists():
            continue
        try:
            with db.CursorDB(ws_db) as cdb:
                data = cdb.get_json("composer.composerData", table="ItemTable")
                if data:
                    for c in data.get("allComposers", []):
                        cid = c.get("composerId", "")
                        if cid and cid not in cid_to_ws:
                            label = os.path.basename(ws["path"])
                            host = ws.get("host")
                            if host:
                                label += f" ({host})"
                            cid_to_ws[cid] = label
                            cid_to_ws_dir[cid] = str(ws["workspace_dir"])
        except Exception:
            continue

    # Scan global DB for all chats — use efficient grouped counting
    results = []
    with db.CursorDB(global_db_path) as gcdb:
        # Two efficient grouped queries instead of N individual ones
        print("  Counting bubble entries...")
        bubble_counts = gcdb.count_keys_by_chat_prefix("bubbleId")
        print("  Counting checkpoint entries...")
        checkpoint_counts = gcdb.count_keys_by_chat_prefix("checkpointId")

        print("  Reading chat metadata...")
        all_cd_keys = gcdb.list_keys("composerData:")

        for key in all_cd_keys:
            cid = key.split(":", 1)[1]
            cd = gcdb.get_json(key)
            if not cd:
                continue
            header_count = len(cd.get("fullConversationHeadersOnly") or []) if isinstance(cd.get("fullConversationHeadersOnly"), list) else 0
            name = cd.get("name", "")
            bubble_count = bubble_counts.get(cid, 0)
            checkpoint_count = checkpoint_counts.get(cid, 0)
            key_count = 1 + bubble_count + checkpoint_count
            primary_count = bubble_count if bubble_count > 0 else header_count

            results.append({
                "composerId": cid,
                "name": name,
                "messageCount": primary_count,
                "headerCount": header_count,
                "keyCount": key_count,
                "bubbleCount": bubble_count,
                "checkpointCount": checkpoint_count,
                "workspace_label": cid_to_ws.get(cid, "unknown"),
                "workspace_dir": cid_to_ws_dir.get(cid, ""),
            })

    results.sort(key=lambda x: x["keyCount"], reverse=True)
    return results


def purge_chats(
    composer_ids: list[str],
    force: bool = False,
) -> tuple[int, int]:
    """Delete chats and all their data from Cursor's databases.

    Removes from the global DB: composerData, bubbleId, checkpointId,
    and messageRequestContext entries. Also removes from
    composer.composerHeaders (3.0+) and workspace allComposers (2.x).

    Args:
        composer_ids: List of composer IDs to delete.
        force: Skip the Cursor-running check.

    Returns (deleted_count, keys_removed).
    """
    if not force and is_cursor_running():
        print(
            "WARNING: Cursor is running. Close Cursor FIRST (Cmd+Q / quit),\n"
            "then run this command, then reopen Cursor.\n"
            "Use --force to override (not recommended).\n",
            file=sys.stderr,
        )
        return 0, 0

    if not composer_ids:
        return 0, 0

    global_db_path = paths.get_global_db_path()
    if not global_db_path.exists():
        return 0, 0

    backup_path = db.backup_db(global_db_path)
    print(f"  Backed up global DB to {backup_path.name}")

    cid_set = set(composer_ids)
    total_keys = 0

    # Delete from global DB (cursorDiskKV)
    write_cdb = db.CursorDB(global_db_path)
    try:
        for cid in composer_ids:
            keys_deleted = 0
            keys_deleted += write_cdb.delete_keys([f"composerData:{cid}"])
            keys_deleted += write_cdb.delete_keys_by_prefix(f"bubbleId:{cid}:")
            keys_deleted += write_cdb.delete_keys_by_prefix(f"checkpointId:{cid}:")
            keys_deleted += write_cdb.delete_keys_by_prefix(f"messageRequestContext:{cid}:")
            total_keys += keys_deleted

        # Remove from composer.composerHeaders (global DB, ItemTable)
        headers = write_cdb.get_json("composer.composerHeaders", table="ItemTable")
        if headers and "allComposers" in headers:
            before = len(headers["allComposers"])
            headers["allComposers"] = [
                c for c in headers["allComposers"]
                if c.get("composerId") not in cid_set
            ]
            if len(headers["allComposers"]) < before:
                write_cdb.write_json(
                    "composer.composerHeaders", headers, table="ItemTable"
                )
    finally:
        write_cdb.close()

    paths.invalidate_headers_cache()

    # Remove from workspace DBs (allComposers + selectedComposerIds)
    for ws in paths.list_all_workspaces():
        ws_db_path = ws["workspace_dir"] / "state.vscdb"
        if not ws_db_path.exists():
            continue
        try:
            ws_cdb = db.CursorDB(ws_db_path)
            try:
                data = ws_cdb.get_json("composer.composerData", table="ItemTable")
                if not data:
                    continue
                changed = False

                if "allComposers" in data:
                    before = len(data["allComposers"])
                    data["allComposers"] = [
                        c for c in data["allComposers"]
                        if c.get("composerId") not in cid_set
                    ]
                    if len(data["allComposers"]) < before:
                        changed = True

                for list_key in ("selectedComposerIds", "lastFocusedComposerIds"):
                    if list_key in data:
                        before = len(data[list_key])
                        data[list_key] = [
                            c for c in data[list_key] if c not in cid_set
                        ]
                        if len(data[list_key]) < before:
                            changed = True

                if changed:
                    ws_cdb.write_json(
                        "composer.composerData", data, table="ItemTable"
                    )
            finally:
                ws_cdb.close()
        except Exception:
            continue

    return len(composer_ids), total_keys
