"""Incremental chat store: immutable objects in append-only packs + a small manifest per chat.

Layout under the store directory (default ``~/.cursaves/store``)::

    packs/pack-<id>.json.gz     {"objects": {sha: json}, "agent": {sha: base64}}
    packs/pack-<id>.idx.json    {"objects": [sha, ...], "agent": [sha, ...]}
    chats/<project>/<composerId>.json.gz   manifest (format 4)

Objects never change, so a push writes one new pack containing only what the
store lacks (like git objects), and a manifest says which objects make up the chat.
Agent blob IDs are already the SHA-256 of their content; other objects are keyed
by the SHA-256 of their canonical JSON.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os
import uuid
from pathlib import Path
from typing import Any, Optional

FORMAT = 4
MAX_PACK_RAW = 120_000_000
_SIMPLE_MAPS = ("bubbleEntries", "contentBlobs", "checkpoints", "messageContexts")


def default_store_dir() -> Path:
    from . import paths

    return paths.get_snapshots_dir().parent / "store"


def object_id(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def conversation_turns(composer_data: dict) -> list[str]:
    """Turn IDs (protobuf field 8, 32 bytes) from composerData.conversationState."""
    state = composer_data.get("conversationState") or ""
    if not isinstance(state, str) or not state.startswith("~"):
        return []
    try:
        data = base64.b64decode(state[1:])
    except Exception:
        return []
    turns: list[str] = []
    i = 0

    def varint() -> int:
        nonlocal i
        result = shift = 0
        while True:
            byte = data[i]
            i += 1
            result |= (byte & 0x7F) << shift
            shift += 7
            if byte < 0x80:
                return result

    try:
        while i < len(data):
            tag = varint()
            wire = tag & 7
            if wire == 0:
                varint()
            elif wire == 1:
                i += 8
            elif wire == 5:
                i += 4
            elif wire == 2:
                length = varint()
                value = data[i : i + length]
                i += length
                if tag >> 3 == 8 and length == 32:
                    turns.append(value.hex())
            else:
                break
    except IndexError:
        pass
    return turns


def compare_turns(local: list[str], remote: list[str]) -> str:
    """identical | remote_ahead | local_ahead | diverged (git-style, on the turn list)."""
    if local == remote:
        return "identical"
    n = min(len(local), len(remote))
    if local[:n] == remote[:n]:
        return "remote_ahead" if len(remote) > len(local) else "local_ahead"
    return "diverged"


class Store:
    def __init__(self, root: Optional[Path] = None):
        self.root = Path(root) if root else default_store_dir()
        self.packs = self.root / "packs"
        self.max_pack_raw = MAX_PACK_RAW
        self._index: Optional[dict[str, dict[str, str]]] = None
        self._cache: dict[str, dict] = {}

    # ── index ───────────────────────────────────────────────────────
    def _load_index(self) -> dict[str, dict[str, str]]:
        if self._index is None:
            index: dict[str, dict[str, str]] = {"objects": {}, "agent": {}}
            for idx in sorted(self.packs.glob("pack-*.idx.json")):
                pack = idx.name[: -len(".idx.json")]
                data = json.loads(idx.read_text())
                for kind in index:
                    for key in data.get(kind, []):
                        index[kind][key] = pack
            self._index = index
        return self._index

    def _pack(self, name: str) -> dict:
        if name not in self._cache:
            with gzip.open(self.packs / f"{name}.json.gz", "rt", encoding="utf-8") as f:
                self._cache[name] = json.load(f)
        return self._cache[name]

    def get(self, kind: str, key: str) -> Any:
        pack = self._load_index()[kind].get(key)
        if pack is None:
            raise KeyError(f"{kind} object {key} missing from store {self.root}")
        return self._pack(pack)[kind][key]

    # ── write ───────────────────────────────────────────────────────
    def _write_packs(self, objects: dict[str, Any], agent: dict[str, str]) -> list[str]:
        """Write new objects as one or more packs, each under ~MAX_PACK_RAW bytes
        uncompressed so a single file stays well below GitHub's 100 MB limit."""
        names: list[str] = []
        cur_o: dict[str, Any] = {}
        cur_a: dict[str, str] = {}
        size = 0
        items = [("o", k, v) for k, v in objects.items()] + [("a", k, v) for k, v in agent.items()]
        for kind, key, value in items:
            cost = len(value) if kind == "a" else len(json.dumps(value, separators=(",", ":")))
            if size and size + cost > self.max_pack_raw:
                names.append(self._write_pack(cur_o, cur_a))
                cur_o, cur_a, size = {}, {}, 0
            (cur_o if kind == "o" else cur_a)[key] = value
            size += cost
        if cur_o or cur_a:
            names.append(self._write_pack(cur_o, cur_a))
        return names

    def _write_pack(self, objects: dict[str, Any], agent: dict[str, str]) -> str:
        self.packs.mkdir(parents=True, exist_ok=True)
        name = f"pack-{uuid.uuid4().hex[:16]}"
        final = self.packs / f"{name}.json.gz"
        tmp = self.packs / f".{name}.tmp"
        with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=6) as f:
            json.dump({"objects": objects, "agent": agent}, f, separators=(",", ":"))
        os.replace(tmp, final)
        idx = self.packs / f"{name}.idx.json"
        idx_tmp = self.packs / f".{name}.idx.tmp"
        idx_tmp.write_text(json.dumps({"objects": sorted(objects), "agent": sorted(agent)}))
        os.replace(idx_tmp, idx)  # index last: a pack without an index is ignored
        self._index = None
        return name

    def save_chat(self, snapshot: dict) -> tuple[Path, dict]:
        """Store a v3 snapshot incrementally. Returns (manifest path, stats)."""
        index = self._load_index()
        new_objects: dict[str, Any] = {}
        new_agent: dict[str, str] = {}

        def put(value: Any) -> str:
            key = object_id(value)
            if key not in index["objects"] and key not in new_objects:
                new_objects[key] = value
            return key

        manifest: dict[str, Any] = {
            "format": FORMAT,
            "version": 3,
            "composerId": snapshot["composerId"],
            "exportedAt": snapshot.get("exportedAt"),
            "sourceMachine": snapshot.get("sourceMachine"),
            "sourceHost": snapshot.get("sourceHost"),
            "sourceProjectPath": snapshot.get("sourceProjectPath"),
            "projectIdentifier": snapshot.get("projectIdentifier"),
            "composerData": snapshot["composerData"],
            "turns": conversation_turns(snapshot["composerData"]),
            "convHeaders": snapshot.get("convHeaders") or [],
            "transcript": snapshot.get("transcript"),
        }
        for name in _SIMPLE_MAPS:
            manifest[name] = {k: put(v) for k, v in (snapshot.get(name) or {}).items()}
        agent_ids = []
        for bid, b64 in (snapshot.get("agentBlobs") or {}).items():
            agent_ids.append(bid)
            if bid not in index["agent"] and bid not in new_agent:
                new_agent[bid] = b64
        manifest["agentBlobs"] = sorted(agent_ids)

        packs = self._write_packs(new_objects, new_agent)
        project = manifest.get("projectIdentifier") or "unknown-project"
        path = self.root / "chats" / project / f"{manifest['composerId']}.json.gz"
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp")
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump(manifest, f, separators=(",", ":"))
        os.replace(tmp, path)  # manifest last: it only ever points at stored objects
        stats = {
            "packs": packs,
            "new_objects": len(new_objects),
            "new_agent_blobs": len(new_agent),
            "reused": sum(len(manifest[m]) for m in _SIMPLE_MAPS) - len(new_objects)
            + len(agent_ids) - len(new_agent),
        }
        return path, stats

    # ── read ────────────────────────────────────────────────────────
    def load_chat(self, manifest_path: Path) -> dict:
        """Rebuild the full v3 snapshot dict from a manifest."""
        with gzip.open(manifest_path, "rt", encoding="utf-8") as f:
            m = json.load(f)
        if m.get("format") != FORMAT:
            raise ValueError(f"{manifest_path} is not a format-{FORMAT} manifest")
        snap = {k: m.get(k) for k in (
            "version", "exportedAt", "sourceMachine", "sourceHost", "sourceProjectPath",
            "projectIdentifier", "composerId", "composerData", "convHeaders", "transcript")}
        for name in _SIMPLE_MAPS:
            snap[name] = {k: self.get("objects", h) for k, h in m[name].items()}
        snap["agentBlobs"] = {bid: self.get("agent", bid) for bid in m["agentBlobs"]}
        return snap


def store_for_manifest(manifest_path: Path) -> Store:
    # <store>/chats/<project>/<id>.json.gz
    return Store(Path(manifest_path).resolve().parents[2])


def is_manifest(path: Path) -> bool:
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            return f.read(64).startswith(f'{{"format":{FORMAT},')
    except (OSError, EOFError):
        return False
