"""``spush`` / ``spull``: git-style incremental sync of chats through the store.

Decisions follow the chats' turn lists: if one side only added turns it is a
fast-forward; if both sides changed, the user decides (nothing is overwritten
silently, and imports always back up the databases first).
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Callable, Optional

from . import db, export, paths
from . import store as chat_store

KEEP_THEIRS = "keep-existing"   # leave the other copy untouched
TAKE_MINE = "take-new"          # replace the other copy with this one


def decide(prompt: str, policy: str, interactive: Optional[bool] = None) -> str:
    """Return KEEP_THEIRS or TAKE_MINE for a conflict. ``policy``: ask|keep|take."""
    if policy == "keep":
        return KEEP_THEIRS
    if policy == "take":
        return TAKE_MINE
    if interactive is None:
        interactive = sys.stdin.isatty()
    if not interactive:
        print("  (no terminal to ask on: keeping the existing copy)", file=sys.stderr)
        return KEEP_THEIRS
    while True:
        answer = input(f"{prompt} [k]eep existing / [r]eplace it: ").strip().lower()
        if answer in ("k", "keep"):
            return KEEP_THEIRS
        if answer in ("r", "replace"):
            return TAKE_MINE


def push_chats(
    st: chat_store.Store,
    snapshots: list[dict],
    policy: str = "ask",
    ask: Callable[..., str] = decide,
) -> dict[str, list[str]]:
    """Store exported snapshots. Returns {'stored': [...], 'skipped': [...], 'kept': [...]}."""
    result: dict[str, list[str]] = {"stored": [], "unchanged": [], "kept": []}
    for snap in snapshots:
        cid = snap["composerId"]
        name = snap["composerData"].get("name") or "Untitled"
        project = snap.get("projectIdentifier") or "unknown-project"
        existing = st.root / "chats" / project / f"{cid}.json.gz"
        if existing.exists():
            stored = st.load_chat(existing)
            relation = chat_store.compare_turns(
                chat_store.conversation_turns(stored["composerData"]),
                chat_store.conversation_turns(snap["composerData"]),
            )
            if relation == "identical":
                result["unchanged"].append(cid)
                print(f"  {name}: unchanged")
                continue
            if relation in ("local_ahead", "diverged"):
                why = (
                    "the shared copy has newer turns than yours"
                    if relation == "local_ahead"
                    else "both the shared copy and yours have new turns"
                )
                print(f"  CONFLICT: {name}: {why}.")
                if ask(f"  Keep the shared copy, or replace it with yours?", policy) == KEEP_THEIRS:
                    result["kept"].append(cid)
                    continue
        _, stats = st.save_chat(snap)
        result["stored"].append(cid)
        print(f"  {name}: stored ({stats['new_objects']} new objects, {stats['new_agent_blobs']} new agent blobs)")
    return result


def local_turns(composer_id: str) -> Optional[list[str]]:
    with db.CursorDB(paths.get_global_db_path()) as cdb:
        data = cdb.get_json(f"composerData:{composer_id}")
    if not isinstance(data, dict):
        return None
    return chat_store.conversation_turns(data)


def plan_pull(
    st: chat_store.Store,
    project_id: str,
    only: Optional[set[str]] = None,
    policy: str = "ask",
    ask: Callable[..., str] = decide,
    turns_of: Callable[[str], Optional[list[str]]] = local_turns,
) -> list[tuple[Path, str]]:
    """Decide what to import. Returns [(manifest, display name)] to import."""
    import gzip
    import json

    folder = st.root / "chats" / project_id
    if not folder.exists():
        have = sorted(p.name for p in (st.root / "chats").glob("*")) if (st.root / "chats").exists() else []
        print(f"No stored chats for project '{project_id}'. Stored projects: {have or 'none'}", file=sys.stderr)
        return []
    todo: list[tuple[Path, str]] = []
    for manifest in sorted(folder.glob("*.json.gz")):
        cid = manifest.name[: -len(".json.gz")]
        if only and cid not in only:
            continue
        with gzip.open(manifest, "rt", encoding="utf-8") as f:
            head = json.load(f)
        name = (head["composerData"].get("name")) or "Untitled"
        theirs = head.get("turns") or []
        mine = turns_of(cid)
        if mine is None:
            print(f"  {name}: new on this machine")
            todo.append((manifest, name))
            continue
        relation = chat_store.compare_turns(mine, theirs)
        if relation == "identical":
            print(f"  {name}: up to date")
        elif relation == "local_ahead":
            print(f"  {name}: you have newer turns here; run spush to share them (not imported)")
        elif relation == "remote_ahead":
            print(f"  {name}: shared copy is ahead, importing")
            todo.append((manifest, name))
        else:
            print(f"  CONFLICT: {name}: both this machine and the shared copy have new turns.")
            if ask("  Keep this machine's copy, or replace it with the shared one?", policy) == TAKE_MINE:
                todo.append((manifest, name))
    return todo


# ── CLI commands ────────────────────────────────────────────────────────


def _git_backend():
    from .backends import GitBackend, get_backend

    backend = get_backend()
    if not isinstance(backend, GitBackend):
        print("Error: store sync supports the git backend only.", file=sys.stderr)
        sys.exit(1)
    return backend


def _policy(args) -> str:
    return {"keep-existing": "keep", "take-new": "take"}.get(getattr(args, "on_conflict", "ask"), "ask")


def cmd_spush(args):
    from . import cli

    backend = _git_backend()
    cli._require_sync_repo()
    snapshots_dir = paths.get_snapshots_dir()
    if backend.has_remote() and not backend.pull(snapshots_dir):
        print("Warning: could not sync with remote, continuing anyway...", file=sys.stderr)

    if args.select:
        result = cli._select_workspace()
        if not result:
            return
        project_path, workspace_dir, source_host = result
    else:
        project_path, workspace_dir, source_host = cli._resolve_project_and_workspace(args)

    composer_ids = None
    if not getattr(args, "all_chats", False):
        composer_ids = cli._select_conversations(project_path, prompt="push", workspace_dir=workspace_dir)
        if not composer_ids:
            print("No conversations selected.")
            return

    print("Exporting...")
    snapshots = []
    conversations = export.get_workspace_conversations(project_path, workspace_dir=workspace_dir)
    with db.CursorDB(paths.get_global_db_path()) as cdb:
        for c in conversations:
            cid = c.get("composerId")
            if not cid or (composer_ids is not None and cid not in composer_ids):
                continue
            snap = export.export_conversation(project_path, cid, _cdb=cdb, source_host=source_host)
            if snap:
                snapshots.append(snap)

    st = chat_store.Store(Path(args.store_dir) if args.store_dir else None)
    result = push_chats(st, snapshots, policy=_policy(args))
    if result["stored"] and backend.has_remote():
        print("  Pushing...", end="", flush=True)
        print(" done" if backend.push(snapshots_dir) else " failed")
    elif result["stored"]:
        backend.push(snapshots_dir)
    print(
        f"\nDone. {len(result['stored'])} stored, {len(result['unchanged'])} unchanged, "
        f"{len(result['kept'])} kept as is."
    )


def cmd_spull(args):
    from . import cli
    from .importer import import_snapshot, is_cursor_running

    backend = _git_backend()
    cli._require_sync_repo()
    snapshots_dir = paths.get_snapshots_dir()
    if backend.has_remote() and not backend.pull(snapshots_dir):
        print("Error: could not pull from the remote.", file=sys.stderr)
        sys.exit(1)

    sandbox = getattr(args, "sandbox_root", None)
    with paths.sandbox_context(Path(sandbox) if sandbox else None):
        if not sandbox and not args.force and is_cursor_running():
            print("Quit Cursor / Grok Build first (or use --force), then retry.", file=sys.stderr)
            sys.exit(1)
        project_path, workspace_dir = cli._resolve_workspace_for_import(args)
        project_id = args.project_id or paths.get_project_identifier(project_path)
        st = chat_store.Store(Path(args.store_dir) if args.store_dir else None)
        todo = plan_pull(st, project_id, only=set(args.chat) or None, policy=_policy(args))
        if args.dry_run:
            print(f"\nDry run: {len(todo)} chat(s) would be imported. Nothing was changed.")
            return
        ok = failed = 0
        for manifest, name in todo:
            print(f"Importing {name}...")
            # Always reset Grok Build's own copy of an imported chat, even in a sandbox
            # (the store is shared with the real profile); otherwise the app merges
            # its stale copy with the import.
            reset = False if args.no_reset_agent_store else True
            if import_snapshot(
                manifest, project_path, target_workspace_dir=workspace_dir,
                replace_existing=True, reset_agent_store=reset,
            ):
                ok += 1
            else:
                failed += 1
        print(f"\nDone: {ok} imported, {failed} failed.")
        if failed:
            sys.exit(1)
