"""Regression and integration tests for cursaves compatibility and safe sync.

All tests run exclusively against temporary directories and temporary SQLite
databases; no real user profile or Cursor/Grok Build database is ever accessed.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cursor_saves import cli, content, db, diagnostics, export, importer, paths


def _create_empty_vscdb(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE IF NOT EXISTS ItemTable (key TEXT UNIQUE, value BLOB)")
    conn.execute("CREATE TABLE IF NOT EXISTS cursorDiskKV (key TEXT UNIQUE, value BLOB)")
    conn.commit()
    conn.close()


def _make_protobuf_conversation_state(blob_ids_hex: list[str]) -> str:
    """Build a synthetic '~' + base64 protobuf payload referencing 32-byte blob IDs."""
    chunks = bytearray()
    for idx, hex_id in enumerate(blob_ids_hex):
        raw_id = bytes.fromhex(hex_id)
        assert len(raw_id) == 32
        # Field number 1, wire type 2 => tag = (1 << 3) | 2 = 0x0A, length = 32 (0x20)
        field_num = 1 if idx % 2 == 0 else 8
        tag = (field_num << 3) | 2
        chunks.append(tag)
        chunks.append(32)
        chunks.extend(raw_id)
    return "~" + base64.b64encode(bytes(chunks)).decode("ascii")


class TempCursorEnv:
    """Context manager providing isolated temporary global DB, workspace dir,
    snapshots dir, and projects/transcripts dir with monkeypatched paths.*."""

    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="cursaves-test-")
        self.root = Path(self._tmp.name)
        self.user_dir = self.root / "Cursor" / "User"
        self.global_db = self.user_dir / "globalStorage" / "state.vscdb"
        self.ws_storage = self.user_dir / "workspaceStorage"
        self.sync_dir = self.root / "sync"
        self.snapshots_dir = self.sync_dir / "snapshots"
        self.projects_dir = self.root / "dot_cursor" / "projects"

        _create_empty_vscdb(self.global_db)
        self.ws_storage.mkdir(parents=True, exist_ok=True)
        self.snapshots_dir.mkdir(parents=True, exist_ok=True)
        self.projects_dir.mkdir(parents=True, exist_ok=True)

        self._patches = [
            mock.patch.object(paths, "get_cursor_user_dir", return_value=self.user_dir),
            mock.patch.object(paths, "get_global_db_path", return_value=self.global_db),
            mock.patch.object(paths, "get_workspace_storage_dir", return_value=self.ws_storage),
            mock.patch.object(paths, "get_sync_dir", return_value=self.sync_dir),
            mock.patch.object(paths, "get_snapshots_dir", return_value=self.snapshots_dir),
            mock.patch.object(paths, "get_cursor_projects_dir", return_value=self.projects_dir),
        ]

    def __enter__(self) -> "TempCursorEnv":
        paths.invalidate_headers_cache()
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *args) -> None:
        for p in reversed(self._patches):
            p.stop()
        paths.invalidate_headers_cache()
        self._tmp.cleanup()

    def create_workspace(self, ws_hash: str, project_path: str, migrated: bool = True) -> Path:
        ws_dir = self.ws_storage / ws_hash
        ws_dir.mkdir(parents=True, exist_ok=True)
        (ws_dir / "workspace.json").write_text(
            json.dumps({"folder": f"file://{project_path}"}), encoding="utf-8"
        )
        ws_db = ws_dir / "state.vscdb"
        _create_empty_vscdb(ws_db)
        with db.CursorDB(ws_db) as cdb:
            if migrated:
                cdb.write_json(
                    "composer.composerData",
                    {"selectedComposerIds": [], "hasMigratedComposerData": True},
                    table="ItemTable",
                )
            else:
                cdb.write_json(
                    "composer.composerData",
                    {"allComposers": [], "selectedComposerIds": []},
                    table="ItemTable",
                )
        return ws_dir

    def write_snapshot(self, snapshot: dict, name: str = "snap.json.gz") -> Path:
        path = self.snapshots_dir / "test-project" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if name.endswith(".gz"):
            with gzip.open(path, "wt", encoding="utf-8") as f:
                json.dump(snapshot, f)
        else:
            path.write_text(json.dumps(snapshot), encoding="utf-8")
        return path


def _base_snapshot(
    composer_id: str = "11111111-1111-1111-1111-111111111111",
    version: int = 3,
    name: str = "Test Chat",
    headers: list | None = None,
    bubbles: dict | None = None,
    checkpoints: dict | None = None,
    message_contexts: dict | None = None,
    content_blobs: dict | None = None,
    agent_blobs: dict | None = None,
    transcript: str | None = None,
    source_path: str = "/home/ubuntu/Projects/demo",
    conversation_map: dict | None = None,
    conversation_state: str = "",
) -> dict:
    cd: dict = {
        "composerId": composer_id,
        "name": name,
        "createdAt": 1730000000000,
        "lastUpdatedAt": 1730000005000,
        "unifiedMode": "agent",
        "fullConversationHeadersOnly": [] if headers is None else headers,
    }
    if conversation_map is not None:
        cd["conversationMap"] = conversation_map
    if conversation_state:
        cd["conversationState"] = conversation_state

    return {
        "version": version,
        "exportedAt": "2026-12-14T10:00:00+00:00",
        "sourceMachine": "test-host",
        "sourceHost": None,
        "sourceProjectPath": source_path,
        "projectIdentifier": "test-project",
        "composerId": composer_id,
        "composerData": cd,
        "contentBlobs": {} if content_blobs is None else content_blobs,
        "bubbleEntries": {} if bubbles is None else bubbles,
        "checkpoints": {} if checkpoints is None else checkpoints,
        "agentBlobs": {} if agent_blobs is None else agent_blobs,
        "transcript": transcript,
        "messageContexts": {} if message_contexts is None else message_contexts,
    }


class TestContentSummaryAndMetadata(unittest.TestCase):
    """Tests for content metrics, sidecar generation/reading, and 192/184 regression."""

    def test_01_current_format_192_bubbles_184_agent_blobs_empty_headers(self):
        """Regression fixture: empty headers, 192 synthetic bubbles, 184 synthetic agent blobs."""
        cid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        bubbles = {
            f"bubble-{i:03d}": {"bubbleId": f"bubble-{i:03d}", "type": 1 if i % 2 == 0 else 2, "text": f"msg {i}"}
            for i in range(192)
        }
        blob_ids = [f"{i:064x}" for i in range(184)]
        raw_blobs = {bid: bytes([i % 256, (i * 7) % 256, 0x00, 0xFF]) for i, bid in enumerate(blob_ids)}
        agent_blobs_b64 = {bid: base64.b64encode(raw).decode("ascii") for bid, raw in raw_blobs.items()}
        conv_state = _make_protobuf_conversation_state(blob_ids)

        with TempCursorEnv() as env:
            ws_dir = env.create_workspace("ws192", "/Users/dev/demo")
            snap = _base_snapshot(
                composer_id=cid,
                name="Large Bubble-Only Session",
                headers=[],
                bubbles=bubbles,
                agent_blobs=agent_blobs_b64,
                source_path="/home/ubuntu/demo",
                conversation_state=conv_state,
            )
            saved_path = export.save_snapshot(snap, env.snapshots_dir)

            # Metadata must report 192 bubbles, 0 headers, hasConversationContent=True
            meta = importer.read_snapshot_meta(saved_path)
            self.assertEqual(meta["bubbleCount"], 192)
            self.assertEqual(meta["headerCount"], 0)
            self.assertEqual(meta["messageCount"], 192)
            self.assertTrue(meta["hasConversationContent"])

            # Import must succeed and write all 192 bubbles + 184 agent blobs byte-for-byte
            ok = importer.import_snapshot(saved_path, "/Users/dev/demo", target_workspace_dir=ws_dir)
            self.assertTrue(ok)

            with db.CursorDB(env.global_db) as cdb:
                local_summary = content.summarize_local_content(cdb, cid)
                self.assertEqual(local_summary.bubble_count, 192)
                self.assertEqual(local_summary.header_count, 0)
                self.assertTrue(local_summary.has_conversation_content)
                for bid, expected in raw_blobs.items():
                    self.assertEqual(
                        cdb.get_item_binary(f"agentKv:blob:{bid}", table="cursorDiskKV"),
                        expected,
                    )

            # Re-export from the imported DB must preserve all 192 bubbles and 184 blobs
            re_exported = export.export_conversation("/Users/dev/demo", cid)
            self.assertIsNotNone(re_exported)
            self.assertEqual(len(re_exported["bubbleEntries"]), 192)
            self.assertEqual(len(re_exported["agentBlobs"]), 184)

    def test_02_metadata_generation_does_not_report_zero_and_excludes_blobs_checkpoints(self):
        """Agent blobs and checkpoints alone must never be counted as conversation messages."""
        snap_bubbles = _base_snapshot(
            headers=[],
            bubbles={"b1": {"text": "hi"}, "b2": {"text": "hello"}},
            checkpoints={"cp1": {"files": []}},
            agent_blobs={"0" * 64: base64.b64encode(b"abc").decode("ascii")},
        )
        meta = content.build_snapshot_metadata(snap_bubbles)
        self.assertEqual(meta["bubbleCount"], 2)
        self.assertEqual(meta["headerCount"], 0)
        self.assertEqual(meta["messageCount"], 2)
        self.assertTrue(meta["hasConversationContent"])

        snap_only_blobs = _base_snapshot(
            headers=[],
            bubbles={},
            checkpoints={"cp1": {"files": []}},
            agent_blobs={"0" * 64: base64.b64encode(b"abc").decode("ascii")},
        )
        summary = content.summarize_snapshot_content(snap_only_blobs)
        self.assertEqual(summary.bubble_count, 0)
        self.assertEqual(summary.header_count, 0)
        self.assertFalse(summary.has_conversation_content)

    def test_03_metadata_reading_old_and_new_sidecars(self):
        """Old sidecars (legacy non-zero, stale zero-count bubble-only) and new sidecars all read properly."""
        with TempCursorEnv() as env:
            # New sidecar
            cid_new = "22222222-2222-2222-2222-222222222222"
            snap_new = _base_snapshot(composer_id=cid_new, headers=[], bubbles={"b1": {"text": "a"}})
            p_new = export.save_snapshot(snap_new, env.snapshots_dir)
            meta_new = importer.read_snapshot_meta(p_new)
            self.assertEqual(meta_new["bubbleCount"], 1)
            self.assertEqual(content.metadata_primary_count(meta_new), 1)
            self.assertEqual(content.metadata_metric_label(meta_new), "bubbles")

            # Old sidecar with non-zero messageCount (legacy header-based)
            cid_old = "33333333-3333-3333-3333-333333333333"
            snap_old = _base_snapshot(
                composer_id=cid_old,
                headers=[{"bubbleId": "h1", "type": 1}, {"bubbleId": "h2", "type": 2}],
                bubbles={},
            )
            p_old = env.write_snapshot(snap_old, f"{cid_old}.json.gz")
            old_sidecar = {
                "composerId": cid_old,
                "name": "Old Chat",
                "messageCount": 2,
                "exportedAt": "2026-01-01T00:00:00+00:00",
                "sourceMachine": "old-mac",
                "sourceProjectPath": "/Users/a/proj",
                "projectIdentifier": "test-project",
                "version": 2,
            }
            (p_old.parent / f"{cid_old}.meta.json").write_text(json.dumps(old_sidecar))
            meta_old = importer.read_snapshot_meta(p_old)
            self.assertEqual(content.metadata_primary_count(meta_old), 2)
            self.assertEqual(content.metadata_metric_label(meta_old), "msgs")

            # Stale old sidecar with messageCount=0 for a bubble-only snapshot -> must recompute!
            cid_stale = "44444444-4444-4444-4444-444444444444"
            snap_stale = _base_snapshot(
                composer_id=cid_stale,
                headers=[],
                bubbles={"b1": {"text": "one"}, "b2": {"text": "two"}, "b3": {"text": "three"}},
            )
            p_stale = env.write_snapshot(snap_stale, f"{cid_stale}.json.gz")
            stale_sidecar = {
                "composerId": cid_stale,
                "name": "Stale Sidecar Chat",
                "messageCount": 0,
                "version": 3,
            }
            (p_stale.parent / f"{cid_stale}.meta.json").write_text(json.dumps(stale_sidecar))
            meta_recomputed = importer.read_snapshot_meta(p_stale)
            self.assertEqual(meta_recomputed["bubbleCount"], 3)
            self.assertEqual(content.metadata_primary_count(meta_recomputed), 3)

    def test_04_fallback_metadata_when_no_sidecar(self):
        """Missing .meta.json falls back to reading snapshot and computing bubbleCount."""
        with TempCursorEnv() as env:
            cid = "55555555-5555-5555-5555-555555555555"
            snap = _base_snapshot(
                composer_id=cid,
                headers=[],
                bubbles={"b1": {"text": "x"}, "b2": {"text": "y"}},
            )
            p = env.write_snapshot(snap, f"{cid}.json.gz")
            self.assertFalse((p.parent / f"{cid}.meta.json").exists())
            meta = importer.read_snapshot_meta(p)
            self.assertEqual(meta["composerId"], cid)
            self.assertEqual(meta["bubbleCount"], 2)
            self.assertEqual(meta["headerCount"], 0)
            self.assertTrue(meta["hasConversationContent"])


class TestEmptyGuardAndLegacyVersions(unittest.TestCase):
    """Tests 5, 6, 7, 8, 24: empty guards, bubble-only, header-only, and v1/v2 compatibility."""

    def test_05_empty_named_conversation_is_skipped(self):
        with TempCursorEnv() as env:
            ws_dir = env.create_workspace("ws5", "/tmp/proj")
            cid = "66666666-6666-6666-6666-666666666661"
            snap = _base_snapshot(composer_id=cid, name="Named Empty Stub", headers=[], bubbles={})
            p = env.write_snapshot(snap, f"{cid}.json.gz")
            ok = importer.import_snapshot(p, "/tmp/proj", target_workspace_dir=ws_dir)
            self.assertTrue(ok)
            with db.CursorDB(env.global_db) as cdb:
                self.assertIsNone(cdb.get_json(f"composerData:{cid}"))

    def test_06_empty_unnamed_conversation_is_skipped(self):
        with TempCursorEnv() as env:
            ws_dir = env.create_workspace("ws6", "/tmp/proj")
            cid = "66666666-6666-6666-6666-666666666662"
            snap = _base_snapshot(composer_id=cid, name="", headers=[], bubbles={})
            p = env.write_snapshot(snap, f"{cid}.json.gz")
            ok = importer.import_snapshot(p, "/tmp/proj", target_workspace_dir=ws_dir)
            self.assertTrue(ok)
            with db.CursorDB(env.global_db) as cdb:
                self.assertIsNone(cdb.get_json(f"composerData:{cid}"))

    def test_07_bubble_only_conversation_with_empty_headers_is_imported(self):
        with TempCursorEnv() as env:
            ws_dir = env.create_workspace("ws7", "/tmp/proj")
            cid = "66666666-6666-6666-6666-666666666663"
            snap = _base_snapshot(
                composer_id=cid,
                name="",  # Even unnamed with empty headers must import if bubbles exist!
                headers=[],
                bubbles={"b1": {"text": "user prompt"}, "b2": {"text": "assistant reply"}},
            )
            p = env.write_snapshot(snap, f"{cid}.json.gz")
            ok = importer.import_snapshot(p, "/tmp/proj", target_workspace_dir=ws_dir)
            self.assertTrue(ok)
            with db.CursorDB(env.global_db) as cdb:
                self.assertIsNotNone(cdb.get_json(f"composerData:{cid}"))
                self.assertEqual(len(cdb.list_keys(f"bubbleId:{cid}:")), 2)

    def test_08_header_only_legacy_conversation_is_imported(self):
        with TempCursorEnv() as env:
            ws_dir = env.create_workspace("ws8", "/tmp/proj")
            cid = "66666666-6666-6666-6666-666666666664"
            snap = _base_snapshot(
                composer_id=cid,
                version=2,
                name="Legacy Header Chat",
                headers=[{"bubbleId": "h1", "type": 1}, {"bubbleId": "h2", "type": 2}],
                bubbles={},
                conversation_map={"h1": {"text": "hello"}, "h2": {"text": "world"}},
            )
            p = env.write_snapshot(snap, f"{cid}.json.gz")
            ok = importer.import_snapshot(p, "/tmp/proj", target_workspace_dir=ws_dir)
            self.assertTrue(ok)
            with db.CursorDB(env.global_db) as cdb:
                cd = cdb.get_json(f"composerData:{cid}")
                self.assertIsNotNone(cd)
                self.assertEqual(len(cd["fullConversationHeadersOnly"]), 2)

    def test_24_older_snapshot_versions_v1_and_v2_remain_importable(self):
        with TempCursorEnv() as env:
            ws_dir = env.create_workspace("ws24", "/tmp/proj")
            for ver, cid in ((1, "77777777-7777-7777-7777-777777777771"), (2, "77777777-7777-7777-7777-777777777772")):
                snap = {
                    "version": ver,
                    "exportedAt": "2025-12-01T00:00:00+00:00",
                    "sourceMachine": "old-machine",
                    "sourceProjectPath": "/tmp/proj",
                    "composerId": cid,
                    "composerData": {
                        "composerId": cid,
                        "name": f"v{ver} chat",
                        "fullConversationHeadersOnly": [{"bubbleId": "m1", "type": 1}],
                        "conversationMap": {"m1": {"text": f"from v{ver}"}},
                    },
                    "contentBlobs": {},
                }
                p = env.write_snapshot(snap, f"{cid}.json")
                ok = importer.import_snapshot(p, "/tmp/proj", target_workspace_dir=ws_dir)
                self.assertTrue(ok, f"v{ver} snapshot should remain importable")
                with db.CursorDB(env.global_db) as cdb:
                    self.assertIsNotNone(cdb.get_json(f"composerData:{cid}"))


class TestConflictDetection(unittest.TestCase):
    """Tests 9–15: content-based conflict detection and safe refusal."""

    def _seed_local(
        self,
        env: TempCursorEnv,
        cid: str,
        bubbles: dict[str, dict],
        headers: list[dict] | None = None,
        conversation_map: dict | None = None,
        name: str = "Local Chat",
    ) -> None:
        cd: dict = {
            "composerId": cid,
            "name": name,
            "fullConversationHeadersOnly": headers or [],
        }
        if conversation_map is not None:
            cd["conversationMap"] = conversation_map
        items: list[tuple[str, str]] = [
            (f"composerData:{cid}", json.dumps(cd, separators=(",", ":"))),
        ]
        for bid, bval in bubbles.items():
            items.append((f"bubbleId:{cid}:{bid}", json.dumps(bval, separators=(",", ":"))))
        with db.CursorDB(env.global_db) as cdb:
            cdb.write_batch(items)

    def test_09_identical_bubble_ids_and_payloads(self):
        cid = "88888888-8888-8888-8888-888888888801"
        bubbles = {"b1": {"text": "one"}, "b2": {"text": "two"}}
        with TempCursorEnv() as env:
            self._seed_local(env, cid, bubbles)
            status = importer._check_conflict(
                env.global_db, cid, set(bubbles.keys()), set(), incoming_bubbles=bubbles
            )
            self.assertEqual(status, "identical")

    def test_10_local_strict_superset(self):
        cid = "88888888-8888-8888-8888-888888888802"
        local_bubbles = {"b1": {"text": "one"}, "b2": {"text": "two"}, "b3": {"text": "three"}}
        inc_bubbles = {"b1": {"text": "one"}, "b2": {"text": "two"}}
        with TempCursorEnv() as env:
            ws_dir = env.create_workspace("ws10", "/tmp/proj")
            self._seed_local(env, cid, local_bubbles)
            status = importer._check_conflict(
                env.global_db, cid, set(inc_bubbles.keys()), set(), incoming_bubbles=inc_bubbles
            )
            self.assertEqual(status, "local_ahead")

            # import_snapshot must skip and leave b3 intact
            snap = _base_snapshot(composer_id=cid, bubbles=inc_bubbles, source_path="/tmp/proj")
            p = env.write_snapshot(snap, f"{cid}.json.gz")
            self.assertTrue(importer.import_snapshot(p, "/tmp/proj", target_workspace_dir=ws_dir))
            with db.CursorDB(env.global_db) as cdb:
                self.assertIsNotNone(cdb.get_json(f"bubbleId:{cid}:b3"))

    def test_11_incoming_strict_superset(self):
        cid = "88888888-8888-8888-8888-888888888803"
        local_bubbles = {"b1": {"text": "one"}}
        inc_bubbles = {"b1": {"text": "one"}, "b2": {"text": "two"}}
        with TempCursorEnv() as env:
            ws_dir = env.create_workspace("ws11", "/tmp/proj")
            self._seed_local(env, cid, local_bubbles)
            status = importer._check_conflict(
                env.global_db, cid, set(inc_bubbles.keys()), set(), incoming_bubbles=inc_bubbles
            )
            self.assertEqual(status, "incoming_newer")

            snap = _base_snapshot(composer_id=cid, bubbles=inc_bubbles, source_path="/tmp/proj")
            p = env.write_snapshot(snap, f"{cid}.json.gz")
            self.assertTrue(importer.import_snapshot(p, "/tmp/proj", target_workspace_dir=ws_dir))
            with db.CursorDB(env.global_db) as cdb:
                self.assertEqual(cdb.get_json(f"bubbleId:{cid}:b2"), {"text": "two"})

    def test_12_divergent_bubble_id_sets_refused_and_local_preserved(self):
        cid = "88888888-8888-8888-8888-888888888804"
        local_bubbles = {"b1": {"text": "shared"}, "b_local": {"text": "local branch"}}
        inc_bubbles = {"b1": {"text": "shared"}, "b_remote": {"text": "remote branch"}}
        with TempCursorEnv() as env:
            ws_dir = env.create_workspace("ws12", "/tmp/proj")
            self._seed_local(env, cid, local_bubbles)
            status = importer._check_conflict(
                env.global_db, cid, set(inc_bubbles.keys()), set(), incoming_bubbles=inc_bubbles
            )
            self.assertEqual(status, "diverged")

            snap = _base_snapshot(composer_id=cid, bubbles=inc_bubbles, source_path="/tmp/proj")
            p = env.write_snapshot(snap, f"{cid}.json.gz")
            # Refused (False), local left completely untouched
            self.assertFalse(importer.import_snapshot(p, "/tmp/proj", target_workspace_dir=ws_dir))
            with db.CursorDB(env.global_db) as cdb:
                self.assertIsNotNone(cdb.get_json(f"bubbleId:{cid}:b_local"))
                self.assertIsNone(cdb.get_json(f"bubbleId:{cid}:b_remote"))

    def test_13_equal_counts_but_different_ids_is_diverged(self):
        cid = "88888888-8888-8888-8888-888888888805"
        local_bubbles = {"b1": {"text": "a"}, "b2": {"text": "b"}}
        inc_bubbles = {"b1": {"text": "a"}, "b3": {"text": "c"}}
        with TempCursorEnv() as env:
            self._seed_local(env, cid, local_bubbles)
            status = importer._check_conflict(
                env.global_db, cid, set(inc_bubbles.keys()), set(), incoming_bubbles=inc_bubbles
            )
            self.assertEqual(status, "diverged")

    def test_14_same_ids_but_conflicting_bubble_payloads_is_diverged(self):
        cid = "88888888-8888-8888-8888-888888888806"
        local_bubbles = {"b1": {"text": "original version"}}
        inc_bubbles = {"b1": {"text": "edited conflicting version"}}
        with TempCursorEnv() as env:
            ws_dir = env.create_workspace("ws14", "/tmp/proj")
            self._seed_local(env, cid, local_bubbles)
            status = importer._check_conflict(
                env.global_db, cid, set(inc_bubbles.keys()), set(), incoming_bubbles=inc_bubbles
            )
            self.assertEqual(status, "diverged")

            snap = _base_snapshot(composer_id=cid, bubbles=inc_bubbles, source_path="/tmp/proj")
            p = env.write_snapshot(snap, f"{cid}.json.gz")
            self.assertFalse(importer.import_snapshot(p, "/tmp/proj", target_workspace_dir=ws_dir))
            with db.CursorDB(env.global_db) as cdb:
                self.assertEqual(cdb.get_json(f"bubbleId:{cid}:b1"), {"text": "original version"})

    def test_15_empty_incoming_bubble_ids_with_content_elsewhere_and_both_empty_ambiguous(self):
        cid = "88888888-8888-8888-8888-888888888807"
        with TempCursorEnv() as env:
            # Local has bubbles {b1}, incoming has empty bubble_ids but header {h_new} -> diverged (NOT local_ahead!)
            self._seed_local(env, cid, {"b1": {"text": "local"}})
            status = importer._check_conflict(
                env.global_db,
                cid,
                incoming_bubble_ids=set(),
                incoming_header_ids={"h_new"},
            )
            self.assertEqual(status, "diverged")

            # Both bubble IDs and header IDs empty -> ambiguous (never "identical"!)
            cid2 = "88888888-8888-8888-8888-888888888808"
            self._seed_local(env, cid2, {}, headers=[])
            status2 = importer._check_conflict(
                env.global_db,
                cid2,
                incoming_bubble_ids=set(),
                incoming_header_ids=set(),
            )
            self.assertEqual(status2, "ambiguous")


class TestRoundTripsAndTranscriptAndPathRewriting(unittest.TestCase):
    """Tests 16–23: round-trips, transcripts, path rewriting, malformed input, and failure safety."""

    def test_16_17_18_19_round_trips_and_isolation(self):
        """Agent blobs, checkpoints, message contexts, and content blobs round-trip cleanly without touching unrelated keys."""
        cid = "99999999-9999-9999-9999-999999999901"
        other_cid = "99999999-9999-9999-9999-999999999999"
        blob_hex = "ab" * 32
        other_blob_hex = "cd" * 32
        raw_blob = bytes(range(256))

        with TempCursorEnv() as env:
            ws_dir = env.create_workspace("ws16", "/Users/dev/target-proj")
            # Seed unrelated records that must not be touched
            with db.CursorDB(env.global_db) as cdb:
                cdb.write_batch([
                    (f"agentKv:blob:{other_blob_hex}", b"untouched-blob"),
                    (f"checkpointId:{other_cid}:cp0", json.dumps({"files": ["keep"]})),
                ])

            snap = _base_snapshot(
                composer_id=cid,
                headers=[],
                bubbles={"b1": {"text": "hello", "uri": "/home/ubuntu/src-proj/app.py"}},
                checkpoints={
                    "cp1": {
                        "files": [{"uri": {"path": "/home/ubuntu/src-proj/app.py"}}],
                        "nonExistentFiles": [],
                    }
                },
                message_contexts={
                    "ctx1": {"attachedFile": "/home/ubuntu/src-proj/README.md", "diff": "+line"}
                },
                content_blobs={"hash123": "full file content blob"},
                agent_blobs={blob_hex: base64.b64encode(raw_blob).decode("ascii")},
                source_path="/home/ubuntu/src-proj",
                conversation_state=_make_protobuf_conversation_state([blob_hex]),
            )
            p = env.write_snapshot(snap, f"{cid}.json.gz")
            ok = importer.import_snapshot(p, "/Users/dev/target-proj", target_workspace_dir=ws_dir)
            self.assertTrue(ok)

            with db.CursorDB(env.global_db) as cdb:
                # Agent blob byte-for-byte + unrelated blob preserved
                self.assertEqual(cdb.get_item_binary(f"agentKv:blob:{blob_hex}", table="cursorDiskKV"), raw_blob)
                self.assertEqual(cdb.get_item_binary(f"agentKv:blob:{other_blob_hex}", table="cursorDiskKV"), b"untouched-blob")
                # Checkpoint rewritten + unrelated checkpoint preserved
                cp = cdb.get_json(f"checkpointId:{cid}:cp1")
                self.assertEqual(cp["files"][0]["uri"]["path"], "/Users/dev/target-proj/app.py")
                self.assertEqual(cdb.get_json(f"checkpointId:{other_cid}:cp0"), {"files": ["keep"]})
                # Message context rewritten
                ctx = cdb.get_json(f"messageRequestContext:{cid}:ctx1")
                self.assertEqual(ctx["attachedFile"], "/Users/dev/target-proj/README.md")
                # Content blob preserved
                self.assertEqual(cdb.get_disk_kv("composer.content.hash123"), "full file content blob")

    def test_20_transcript_restore_and_conflict_handling(self):
        """Test absent transcript, missing native dir, valid restore, identical, and conflicting transcript."""
        target_proj = "/Users/dev/my-app"
        sanitized = paths.sanitize_project_path(target_proj)

        with TempCursorEnv() as env:
            ws_dir = env.create_workspace("ws20", target_proj)

            # 1. Absent transcript -> succeeds, nothing written
            cid1 = "aaaaaaaa-0000-0000-0000-000000000001"
            p1 = env.write_snapshot(
                _base_snapshot(composer_id=cid1, bubbles={"b1": {"text": "a"}}, transcript=None, source_path=target_proj),
                f"{cid1}.json.gz",
            )
            self.assertTrue(importer.import_snapshot(p1, target_proj, target_workspace_dir=ws_dir))

            # 2. Valid transcript, but native transcript dir does NOT exist -> does NOT create dir, still succeeds
            cid2 = "aaaaaaaa-0000-0000-0000-000000000002"
            transcript_dir = env.projects_dir / sanitized / "agent-transcripts"
            self.assertFalse(transcript_dir.exists())
            p2 = env.write_snapshot(
                _base_snapshot(composer_id=cid2, bubbles={"b1": {"text": "b"}}, transcript="user: hi\n", source_path=target_proj),
                f"{cid2}.json.gz",
            )
            self.assertTrue(importer.import_snapshot(p2, target_proj, target_workspace_dir=ws_dir))
            self.assertFalse(transcript_dir.exists())

            # 3. Native transcript dir exists -> restores atomically
            transcript_dir.mkdir(parents=True, exist_ok=True)
            cid3 = "aaaaaaaa-0000-0000-0000-000000000003"
            p3 = env.write_snapshot(
                _base_snapshot(composer_id=cid3, bubbles={"b1": {"text": "c"}}, transcript="user: hello\nassistant: hi\n", source_path=target_proj),
                f"{cid3}.json.gz",
            )
            self.assertTrue(importer.import_snapshot(p3, target_proj, target_workspace_dir=ws_dir))
            t3 = transcript_dir / f"{cid3}.txt"
            self.assertTrue(t3.exists())
            self.assertEqual(t3.read_text(encoding="utf-8"), "user: hello\nassistant: hi\n")

            # 4. Existing identical transcript -> succeeds cleanly
            ok_ident, status_ident = importer._restore_transcript(cid3, "user: hello\nassistant: hi\n", target_proj)
            self.assertTrue(ok_ident)
            self.assertEqual(status_ident, "identical")

            # 5. Existing conflicting transcript -> fails safely, existing file untouched!
            cid4 = "aaaaaaaa-0000-0000-0000-000000000004"
            t4 = transcript_dir / f"{cid4}.txt"
            t4.write_text("local existing transcript", encoding="utf-8")
            p4 = env.write_snapshot(
                _base_snapshot(composer_id=cid4, bubbles={"b1": {"text": "d"}}, transcript="different incoming transcript", source_path=target_proj),
                f"{cid4}.json.gz",
            )
            self.assertFalse(importer.import_snapshot(p4, target_proj, target_workspace_dir=ws_dir))
            self.assertEqual(t4.read_text(encoding="utf-8"), "local existing transcript")

    def test_21_path_rewriting_windows_wsl_macos_and_boundaries(self):
        """Explicit source->target mapping across Windows, WSL, macOS without substring corruption."""
        # WSL -> local macOS (vscode-remote:// becomes valid local file:// URI, never invalid hybrid)
        data_wsl = {
            "exact": "/home/ubuntu/Projects/app",
            "sub": "/home/ubuntu/Projects/app/src/main.py",
            "uri": "file:///home/ubuntu/Projects/app/src/main.py",
            "remote": "vscode-remote://wsl%2Bubuntu/home/ubuntu/Projects/app/src/main.py",
            "remote_uri_dict": {
                "$mid": 1,
                "scheme": "vscode-remote",
                "authority": "wsl+ubuntu",
                "path": "/home/ubuntu/Projects/app/src/main.py",
                "fsPath": "/home/ubuntu/Projects/app/src/main.py",
                "external": "vscode-remote://wsl%2Bubuntu/home/ubuntu/Projects/app/src/main.py",
            },
            "unrelated_remote_dict": {
                "scheme": "vscode-remote",
                "authority": "wsl+ubuntu",
                "path": "/home/ubuntu/other-repo/a.py",
                "external": "vscode-remote://wsl%2Bubuntu/home/ubuntu/other-repo/a.py",
            },
            "sibling": "/home/ubuntu/Projects/app-v2/src/main.py",
            "prose": "See /home/ubuntu/Projects/app for notes",
            "embedded_json": '{"target_file":"/home/ubuntu/Projects/app/src/main.py"}',
            "conversationState": "~should-never-touch-/home/ubuntu/Projects/app",
        }
        out_mac = importer.rewrite_paths(data_wsl, "/home/ubuntu/Projects/app", "/Users/aneeq/Projects/app")
        self.assertEqual(out_mac["exact"], "/Users/aneeq/Projects/app")
        self.assertEqual(out_mac["sub"], "/Users/aneeq/Projects/app/src/main.py")
        self.assertEqual(out_mac["uri"], "file:///Users/aneeq/Projects/app/src/main.py")
        self.assertEqual(out_mac["remote"], "file:///Users/aneeq/Projects/app/src/main.py")
        self.assertEqual(out_mac["remote_uri_dict"]["scheme"], "file")
        self.assertNotIn("authority", out_mac["remote_uri_dict"])
        self.assertEqual(out_mac["remote_uri_dict"]["path"], "/Users/aneeq/Projects/app/src/main.py")
        self.assertEqual(out_mac["remote_uri_dict"]["external"], "file:///Users/aneeq/Projects/app/src/main.py")
        self.assertEqual(out_mac["unrelated_remote_dict"]["scheme"], "vscode-remote")
        self.assertEqual(out_mac["unrelated_remote_dict"]["authority"], "wsl+ubuntu")
        self.assertEqual(out_mac["sibling"], "/home/ubuntu/Projects/app-v2/src/main.py")
        self.assertEqual(out_mac["prose"], "See /home/ubuntu/Projects/app for notes")
        self.assertEqual(out_mac["embedded_json"], '{"target_file":"/home/ubuntu/Projects/app/src/main.py"}')
        self.assertEqual(out_mac["conversationState"], "~should-never-touch-/home/ubuntu/Projects/app")

        # Explicit remote target authority preserves vscode-remote:// with target authority
        out_ssh = importer.rewrite_paths(
            data_wsl,
            "/home/ubuntu/Projects/app",
            "/srv/work/app",
            target_remote_authority="ssh-remote%2Bprod",
        )
        self.assertEqual(out_ssh["remote"], "vscode-remote://ssh-remote%2Bprod/srv/work/app/src/main.py")
        self.assertEqual(out_ssh["remote_uri_dict"]["scheme"], "vscode-remote")
        self.assertEqual(out_ssh["remote_uri_dict"]["authority"], "ssh-remote+prod")

        # Windows -> macOS
        data_win = {
            "exact": r"C:\Users\aneeq\Projects\app",
            "sub": r"C:\Users\aneeq\Projects\app\pkg\mod.py",
            "uri": "file:///C:/Users/aneeq/Projects/app/pkg/mod.py",
            "sibling": r"C:\Users\aneeq\Projects\app2\pkg\mod.py",
        }
        out_from_win = importer.rewrite_paths(data_win, r"C:\Users\aneeq\Projects\app", "/Users/aneeq/Projects/app")
        self.assertEqual(out_from_win["exact"], "/Users/aneeq/Projects/app")
        self.assertEqual(out_from_win["sub"], "/Users/aneeq/Projects/app/pkg/mod.py")
        self.assertEqual(out_from_win["uri"], "file:///Users/aneeq/Projects/app/pkg/mod.py")
        self.assertEqual(out_from_win["sibling"], r"C:\Users\aneeq\Projects\app2\pkg\mod.py")

        # macOS -> Windows
        data_mac = {
            "exact": "/Users/aneeq/Projects/app",
            "sub": "/Users/aneeq/Projects/app/pkg/mod.py",
            "uri": "file:///Users/aneeq/Projects/app/pkg/mod.py",
        }
        out_to_win = importer.rewrite_paths(data_mac, "/Users/aneeq/Projects/app", r"C:\Users\aneeq\Projects\app")
        self.assertEqual(out_to_win["exact"], r"C:\Users\aneeq\Projects\app")
        self.assertEqual(out_to_win["sub"], r"C:\Users\aneeq\Projects\app\pkg\mod.py")
        self.assertEqual(out_to_win["uri"], "file:///C:/Users/aneeq/Projects/app/pkg/mod.py")

    def test_22_malformed_snapshot_and_invalid_base64_rejected_before_writes(self):
        with TempCursorEnv() as env:
            ws_dir = env.create_workspace("ws22", "/tmp/proj")
            cid = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb1"

            # Invalid base64 in agentBlobs
            bad_b64_snap = _base_snapshot(
                composer_id=cid,
                bubbles={"b1": {"text": "hi"}},
                agent_blobs={"0" * 64: "!!!not-valid-base64!!!"},
                source_path="/tmp/proj",
            )
            p_bad_b64 = env.write_snapshot(bad_b64_snap, "bad_b64.json.gz")
            self.assertFalse(importer.import_snapshot(p_bad_b64, "/tmp/proj", target_workspace_dir=ws_dir))

            # Malformed bubbleEntries (list instead of dict)
            bad_type_snap = _base_snapshot(composer_id=cid, source_path="/tmp/proj")
            bad_type_snap["bubbleEntries"] = ["not", "a", "dict"]
            p_bad_type = env.write_snapshot(bad_type_snap, "bad_type.json.gz")
            self.assertFalse(importer.import_snapshot(p_bad_type, "/tmp/proj", target_workspace_dir=ws_dir))

            # Verify NOTHING was written to global DB and no backup was created
            with db.CursorDB(env.global_db) as cdb:
                self.assertEqual(cdb.list_keys(), [])
            backups = list(env.global_db.parent.glob("*.backup_*"))
            self.assertEqual(backups, [])

    def test_23_failed_import_reports_failure_and_does_not_claim_success(self):
        """Workspace registration failure or DB write failure must return False."""
        with TempCursorEnv() as env:
            ws_dir = env.create_workspace("ws23", "/tmp/proj")
            cid = "cccccccc-cccc-cccc-cccc-ccccccccccc1"
            snap = _base_snapshot(composer_id=cid, bubbles={"b1": {"text": "hi"}}, source_path="/tmp/proj")
            p = env.write_snapshot(snap, f"{cid}.json.gz")

            # Simulate DB write failure mid-transaction -> returns False, nothing written
            with mock.patch.object(db.CursorDB, "write_batch", side_effect=sqlite3.OperationalError("disk full")):
                self.assertFalse(importer.import_snapshot(p, "/tmp/proj", target_workspace_dir=ws_dir))
            with db.CursorDB(env.global_db) as cdb:
                self.assertIsNone(cdb.get_json(f"composerData:{cid}"))

            # Simulate workspace registration failure -> returns False (never reports success)
            with mock.patch.object(importer, "_register_in_workspace", side_effect=OSError("ws locked")):
                self.assertFalse(importer.import_snapshot(p, "/tmp/proj", target_workspace_dir=ws_dir))


class TestSyncStatusAndPrefixSafety(unittest.TestCase):
    """Additional tests for sync status helpers and exact SQLite prefix escaping."""

    def test_sync_and_push_status_use_bubble_counts(self):
        cid = "dddddddd-dddd-dddd-dddd-ddddddddddd1"
        with TempCursorEnv() as env:
            ws_dir = env.create_workspace("ws_sync", "/tmp/proj")
            snap = _base_snapshot(
                composer_id=cid,
                headers=[],
                bubbles={"b1": {"text": "1"}, "b2": {"text": "2"}},
                source_path="/tmp/proj",
            )
            saved = export.save_snapshot(snap, env.snapshots_dir)

            # Before import: not_local
            self.assertEqual(importer.get_sync_status_for_snapshot(cid, 2), "not_local")

            # After import: up_to_date
            self.assertTrue(importer.import_snapshot(saved, "/tmp/proj", target_workspace_dir=ws_dir))
            self.assertEqual(importer.get_sync_status_for_snapshot(cid, 2), "up_to_date")
            self.assertEqual(importer.get_push_status_for_conversation(cid, "test-project"), "up_to_date")

            # Add one more local bubble -> local_ahead
            with db.CursorDB(env.global_db) as cdb:
                cdb.write_json(f"bubbleId:{cid}:b3", {"text": "3"})
            self.assertEqual(importer.get_sync_status_for_snapshot(cid, 2), "local_ahead")
            self.assertEqual(importer.get_push_status_for_conversation(cid, "test-project"), "local_ahead")

    def test_exact_prefix_escaping_for_underscores_in_composer_id(self):
        """Subagent IDs like task-toolu_123 must not match task-tooluX123 via SQLite LIKE '_' wildcard."""
        with TempCursorEnv() as env:
            with db.CursorDB(env.global_db) as cdb:
                cdb.write_json("bubbleId:task-toolu_123:b1", {"text": "real"})
                cdb.write_json("bubbleId:task-tooluX123:b1", {"text": "other"})

            with db.CursorDB(env.global_db) as cdb:
                keys = cdb.list_keys("bubbleId:task-toolu_123:")
                self.assertEqual(keys, ["bubbleId:task-toolu_123:b1"])


class TestConflictDiagnostics(unittest.TestCase):
    """Tests for read-only conflict diagnostic reporting and exact divergence reasons."""

    def _seed_local(
        self,
        env: TempCursorEnv,
        cid: str,
        bubbles: dict[str, dict],
        headers: list[dict] | None = None,
    ) -> None:
        cd = {
            "composerId": cid,
            "name": "Diag Chat",
            "fullConversationHeadersOnly": headers or [],
        }
        items: list[tuple[str, str]] = [
            (f"composerData:{cid}", json.dumps(cd, separators=(",", ":"))),
        ]
        for bid, bval in bubbles.items():
            items.append((f"bubbleId:{cid}:{bid}", json.dumps(bval, separators=(",", ":"))))
        with db.CursorDB(env.global_db) as cdb:
            cdb.write_batch(items)

    def test_diag_shared_payload_hash_mismatch_caps_samples_and_hides_content(self):
        cid = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeee01"
        local_bubbles = {f"b{i:02d}": {"text": f"SECRET_LOCAL_CONTENT_{i}"} for i in range(8)}
        inc_bubbles = {
            f"b{i:02d}": {
                "text": f"SECRET_LOCAL_CONTENT_{i}" if i == 0 else f"SECRET_REMOTE_CONTENT_{i}"
            }
            for i in range(8)
        }
        with TempCursorEnv() as env:
            ws_dir = env.create_workspace("ws_diag1", "/tmp/proj")
            self._seed_local(env, cid, local_bubbles)
            diag = importer._check_conflict_detailed(
                env.global_db,
                cid,
                set(inc_bubbles.keys()),
                set(),
                incoming_bubbles=inc_bubbles,
            )
            self.assertEqual(diag.status, "diverged")
            self.assertEqual(diag.reason, "shared_bubble_payload_hash_mismatch")
            self.assertEqual(diag.local_bubble_count, 8)
            self.assertEqual(diag.incoming_bubble_count, 8)
            self.assertEqual(diag.shared_bubble_count, 8)
            self.assertEqual(diag.local_only_bubble_count, 0)
            self.assertEqual(diag.incoming_only_bubble_count, 0)
            self.assertEqual(diag.mismatched_payload_count, 7)
            self.assertEqual(diag.mismatched_payload_sample_ids, ("b01", "b02", "b03", "b04", "b05"))

            formatted = importer.format_conflict_diagnostics(diag)
            self.assertIn("shared_bubble_payload_hash_mismatch", formatted)
            self.assertIn("7 shared ID(s) differ", formatted)
            self.assertIn("b01, b02, b03, b04, b05", formatted)
            self.assertNotIn("SECRET_LOCAL_CONTENT", formatted)
            self.assertNotIn("SECRET_REMOTE_CONTENT", formatted)

            # Verify import_snapshot prints diagnostics to stderr on refusal
            snap = _base_snapshot(composer_id=cid, bubbles=inc_bubbles, source_path="/tmp/proj")
            p = env.write_snapshot(snap, f"{cid}.json.gz")
            import io
            from contextlib import redirect_stderr

            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                ok = importer.import_snapshot(p, "/tmp/proj", target_workspace_dir=ws_dir)
            self.assertFalse(ok)
            stderr_text = err_buf.getvalue()
            self.assertIn("Conflict diagnostics:", stderr_text)
            self.assertIn("shared_bubble_payload_hash_mismatch", stderr_text)
            self.assertNotIn("SECRET_LOCAL_CONTENT", stderr_text)

    def test_diag_both_sides_have_unique_bubble_ids(self):
        cid = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeee02"
        local_bubbles = {"b1": {"text": "same"}, "b_loc1": {"text": "l1"}, "b_loc2": {"text": "l2"}}
        inc_bubbles = {"b1": {"text": "same"}, "b_inc1": {"text": "r1"}}
        with TempCursorEnv() as env:
            self._seed_local(env, cid, local_bubbles)
            diag = importer._check_conflict_detailed(
                env.global_db,
                cid,
                set(inc_bubbles.keys()),
                set(),
                incoming_bubbles=inc_bubbles,
            )
            self.assertEqual(diag.status, "diverged")
            self.assertEqual(diag.reason, "both_sides_have_unique_bubble_ids")
            self.assertEqual(diag.local_bubble_count, 3)
            self.assertEqual(diag.incoming_bubble_count, 2)
            self.assertEqual(diag.shared_bubble_count, 1)
            self.assertEqual(diag.local_only_bubble_count, 2)
            self.assertEqual(diag.incoming_only_bubble_count, 1)
            self.assertEqual(diag.mismatched_payload_count, 0)

    def test_diag_both_sides_have_unique_header_ids(self):
        cid = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeee03"
        shared = {"b1": {"text": "same"}}
        with TempCursorEnv() as env:
            self._seed_local(
                env,
                cid,
                shared,
                headers=[{"bubbleId": "b1", "type": 1}, {"bubbleId": "h_local", "type": 2}],
            )
            diag = importer._check_conflict_detailed(
                env.global_db,
                cid,
                set(shared.keys()),
                incoming_header_ids={"b1", "h_remote_1", "h_remote_2"},
                incoming_bubbles=shared,
            )
            self.assertEqual(diag.status, "diverged")
            self.assertEqual(diag.reason, "both_sides_have_unique_header_ids")
            self.assertEqual(diag.local_header_count, 2)
            self.assertEqual(diag.incoming_header_count, 3)
            self.assertEqual(diag.local_only_header_count, 1)
            self.assertEqual(diag.incoming_only_header_count, 2)

    def test_diag_asymmetric_header_and_ambiguous_reasons(self):
        cid1 = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeee04"
        cid2 = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeee05"
        cid3 = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeee06"
        with TempCursorEnv() as env:
            self._seed_local(env, cid1, {"b1": {"text": "local"}})
            d1 = importer._check_conflict_detailed(
                env.global_db, cid1, set(), incoming_header_ids={"h_new"}
            )
            self.assertEqual(d1.status, "diverged")
            self.assertEqual(d1.reason, "incoming_headers_contain_ids_missing_from_local_bubbles")

            self._seed_local(env, cid2, {}, headers=[{"bubbleId": "h_only_local", "type": 1}])
            d2 = importer._check_conflict_detailed(
                env.global_db, cid2, {"b_inc"}, incoming_header_ids=set()
            )
            self.assertEqual(d2.status, "diverged")
            self.assertEqual(d2.reason, "local_headers_contain_ids_missing_from_incoming_bubbles")

            self._seed_local(env, cid3, {}, headers=[])
            d3 = importer._check_conflict_detailed(
                env.global_db, cid3, set(), incoming_header_ids=set()
            )
            self.assertEqual(d3.status, "ambiguous")
            self.assertEqual(d3.reason, "no_comparable_ids_on_either_side")


class TestBubblePayloadDiagnostics(unittest.TestCase):
    """Tests for read-only recursive JSON payload diff diagnostics (diagnostics.py)."""

    def test_recursive_json_diff_detects_all_categories_and_types(self):
        local = {
            "text": "LOCAL_SECRET_PROMPT",
            "metadata": {"timestamp": 100, "extra_local": True},
            "content": [{"value": "LOCAL_CODE_SNIPPET"}, {"value": "same"}],
            "count": 1,
            "flag": True,
        }
        incoming = {
            "text": "INCOMING_SECRET_PROMPT",
            "metadata": {"timestamp": 200, "extra_incoming": None},
            "content": [{"value": "INCOMING_CODE_SNIPPET"}, {"value": "same"}, {"value": "extra"}],
            "count": "1",
            "flag": 1,
        }
        diffs = diagnostics.diff_json_structures(local, incoming)
        by_path = {d.path: d for d in diffs}

        self.assertEqual(by_path["$.text"].kind, "scalar_mismatch")
        self.assertEqual((by_path["$.text"].local_type, by_path["$.text"].incoming_type), ("string", "string"))

        self.assertEqual(by_path["$.metadata.timestamp"].kind, "scalar_mismatch")
        self.assertEqual((by_path["$.metadata.timestamp"].local_type, by_path["$.metadata.timestamp"].incoming_type), ("number", "number"))

        self.assertEqual(by_path["$.metadata.extra_local"].kind, "missing_on_incoming")
        self.assertEqual((by_path["$.metadata.extra_local"].local_type, by_path["$.metadata.extra_local"].incoming_type), ("boolean", None))

        self.assertEqual(by_path["$.metadata.extra_incoming"].kind, "missing_on_local")
        self.assertEqual((by_path["$.metadata.extra_incoming"].local_type, by_path["$.metadata.extra_incoming"].incoming_type), (None, "null"))

        self.assertEqual(by_path["$.content[0].value"].kind, "scalar_mismatch")
        self.assertEqual(by_path["$.content[2]"].kind, "missing_on_local")
        self.assertEqual(by_path["$.content[2]"].incoming_type, "object")

        self.assertEqual(by_path["$.count"].kind, "type_mismatch")
        self.assertEqual((by_path["$.count"].local_type, by_path["$.count"].incoming_type), ("number", "string"))

        # bool vs int must be classified as boolean vs number (not both number!)
        self.assertEqual(by_path["$.flag"].kind, "type_mismatch")
        self.assertEqual((by_path["$.flag"].local_type, by_path["$.flag"].incoming_type), ("boolean", "number"))

    def test_aggregation_path_rewriting_privacy_and_read_only_cli(self):
        cid = "ffffffff-ffff-ffff-ffff-fffffffffff1"
        src_path = "/home/ubuntu/Projects/demo"
        tgt_path = "/Users/dev/Projects/demo"

        local_bubbles = {}
        inc_bubbles = {}
        # 10 shared bubbles:
        # - 1 identical (b00)
        # - 9 mismatched:
        #   - $.metadata.version differs in ALL 9 (ubiquitous: 100%)
        #   - $.fileUri differs in 5 because local kept unrewritten WSL path while incoming gets rewritten to macOS
        #   - $.rareNote differs in 2 (subset: 22.2%)
        for i in range(10):
            bid = f"b{i:02d}"
            if i == 0:
                b = {"text": "SAME_SECRET_0", "metadata": {"version": 1}, "fileUri": f"{tgt_path}/a.py"}
                local_bubbles[bid] = b
                inc_bubbles[bid] = dict(b, fileUri=f"{src_path}/a.py")
            else:
                local_b = {
                    "text": f"LOCAL_SECRET_TEXT_{i}",
                    "metadata": {"version": 1},
                    "fileUri": f"{src_path}/f{i}.py" if i <= 5 else f"{tgt_path}/f{i}.py",
                }
                inc_b = {
                    "text": f"LOCAL_SECRET_TEXT_{i}",
                    "metadata": {"version": 2},
                    "fileUri": f"{src_path}/f{i}.py",
                }
                if i in (1, 2):
                    inc_b["rareNote"] = f"INCOMING_TOOL_ARG_SECRET_{i}"
                local_bubbles[bid] = local_b
                inc_bubbles[bid] = inc_b

        with TempCursorEnv() as env:
            items = [
                (f"composerData:{cid}", json.dumps({"composerId": cid, "name": "Conflict Chat", "fullConversationHeadersOnly": []})),
            ] + [
                (f"bubbleId:{cid}:{bid}", json.dumps(bval, separators=(",", ":")))
                for bid, bval in local_bubbles.items()
            ]
            with db.CursorDB(env.global_db) as cdb:
                cdb.write_batch(items)

            snap = _base_snapshot(
                composer_id=cid,
                name="Conflict Chat",
                headers=[],
                bubbles=inc_bubbles,
                source_path=src_path,
            )
            snap_path = env.write_snapshot(snap, f"{cid}.json.gz")
            db_bytes_before = env.global_db.read_bytes()

            report = diagnostics.diagnose_snapshot_bubble_payloads(
                snap_path,
                target_project_path=tgt_path,
                global_db_path=env.global_db,
            )

            # Strictly read-only: DB bytes unchanged and no backup created
            self.assertEqual(env.global_db.read_bytes(), db_bytes_before)
            self.assertEqual(list(env.global_db.parent.glob("*.backup_*")), [])

            self.assertEqual(report.total_shared_bubbles, 10)
            self.assertEqual(report.mismatched_bubbles, 9)
            self.assertEqual(report.path_stats["$.metadata.version"].bubble_count, 9)
            self.assertEqual(report.path_stats["$.metadata.version"].scalar_mismatch, 9)
            self.assertIn("$.metadata.version", report.ubiquitous_paths)

            self.assertEqual(report.path_stats["$.fileUri"].bubble_count, 5)
            self.assertIn("$.fileUri", report.rewrite_overlap_paths)
            self.assertEqual(report.rewrite_path_counts["$.fileUri"], 10)

            self.assertEqual(report.path_stats["$.rareNote"].bubble_count, 2)
            self.assertEqual(report.path_stats["$.rareNote"].missing_on_local, 2)
            self.assertIn("$.rareNote", report.subset_paths)

            # Sample bubbles capped at 5
            self.assertEqual(len(report.sample_bubbles), 5)

            # Privacy: formatted output must NOT contain any secret text or tool args
            text = diagnostics.format_diagnostic_report(report)
            self.assertIn("$.metadata.version", text)
            self.assertIn("$.fileUri", text)
            self.assertIn("$.rareNote", text)
            self.assertNotIn("LOCAL_SECRET_TEXT", text)
            self.assertNotIn("INCOMING_TOOL_ARG_SECRET", text)
            self.assertNotIn("SAME_SECRET_0", text)

            # Standalone CLI runs cleanly
            import io
            from contextlib import redirect_stdout

            out = io.StringIO()
            with redirect_stdout(out):
                rc = diagnostics.main([
                    "--target-project", tgt_path,
                    "--snapshot", str(snap_path),
                    "--global-db", str(env.global_db),
                ])
            self.assertEqual(rc, 0)
            self.assertIn("$.metadata.version", out.getvalue())
            self.assertNotIn("LOCAL_SECRET_TEXT", out.getvalue())

    def test_embedded_json_string_diagnostics_params_and_raw_args(self):
        """Test JSON formatting-only, key ordering, missing props, scalar diffs, arrays, and non-JSON strings."""
        cid = "ffffffff-ffff-ffff-ffff-fffffffffff2"
        src_path = "/home/ubuntu/Projects/demo"
        tgt_path = "/Users/dev/Projects/demo"

        local_bubbles = {
            # 1. formatting_only in params, key_ordering_only in rawArgs
            "b01": {
                "toolFormerData": {
                    "params": '{"a": 1, "b": "SECRET_FMT"}',
                    "rawArgs": '{"first": 1, "second": "SECRET_ORDER"}',
                }
            },
            # 2. missing/additional property in params, scalar diff in rawArgs
            "b02": {
                "toolFormerData": {
                    "params": '{"path": "SECRET_PATH_A", "extraLocal": true}',
                    "rawArgs": '{"target_file": "/Users/dev/Projects/demo/a.py"}',
                }
            },
            # 3. array ordering-only in params, array contents diff in rawArgs
            "b03": {
                "toolFormerData": {
                    "params": '{"items": [1, 2, 3]}',
                    "rawArgs": '{"args": ["SECRET_ARG_1", "SECRET_ARG_2"]}',
                }
            },
            # 4. non-JSON whitespace/line-ending difference in params, non-JSON genuine diff in rawArgs
            "b04": {
                "toolFormerData": {
                    "params": "SECRET_RAW_LINE1\r\nSECRET_RAW_LINE2",
                    "rawArgs": "  SECRET_TRIM_ONLY  ",
                }
            },
            # 5 & 6. extra bubbles to verify 5-sample cap
            "b05": {
                "toolFormerData": {
                    "params": '{"k": "SECRET_V1"}',
                    "rawArgs": "not json local",
                }
            },
            "b06": {
                "toolFormerData": {
                    "params": '{"k": "SECRET_V2"}',
                    "rawArgs": "still not json local",
                }
            },
        }
        inc_bubbles = {
            "b01": {
                "toolFormerData": {
                    "params": '{"a":1,"b":"SECRET_FMT"}',
                    "rawArgs": '{"second":"SECRET_ORDER","first":1}',
                }
            },
            "b02": {
                "toolFormerData": {
                    "params": '{"path": "SECRET_PATH_A", "extraIncoming": 42}',
                    "rawArgs": '{"target_file": "/home/ubuntu/Projects/demo/a.py"}',
                }
            },
            "b03": {
                "toolFormerData": {
                    "params": '{"items": [3, 1, 2]}',
                    "rawArgs": '{"args": ["SECRET_ARG_1", "SECRET_ARG_3", "SECRET_ARG_4"]}',
                }
            },
            "b04": {
                "toolFormerData": {
                    "params": "SECRET_RAW_LINE1\nSECRET_RAW_LINE2",
                    "rawArgs": "SECRET_TRIM_ONLY",
                }
            },
            "b05": {
                "toolFormerData": {
                    "params": '{"k": "SECRET_V1_DIFF"}',
                    "rawArgs": "not json incoming different",
                }
            },
            "b06": {
                "toolFormerData": {
                    "params": '{"k": "SECRET_V2_DIFF"}',
                    "rawArgs": "still not json incoming diff",
                }
            },
        }

        with TempCursorEnv() as env:
            items = [
                (f"composerData:{cid}", json.dumps({"composerId": cid, "name": "Tool Args Chat", "fullConversationHeadersOnly": []})),
            ] + [
                (f"bubbleId:{cid}:{bid}", json.dumps(bval, separators=(",", ":")))
                for bid, bval in local_bubbles.items()
            ]
            with db.CursorDB(env.global_db) as cdb:
                cdb.write_batch(items)

            snap = _base_snapshot(
                composer_id=cid,
                name="Tool Args Chat",
                headers=[],
                bubbles=inc_bubbles,
                source_path=src_path,
            )
            snap_path = env.write_snapshot(snap, f"{cid}.json.gz")
            report = diagnostics.diagnose_snapshot_bubble_payloads(
                snap_path, target_project_path=tgt_path, global_db_path=env.global_db
            )

            params_rep = report.json_string_field_reports["$.toolFormerData.params"]
            raw_rep = report.json_string_field_reports["$.toolFormerData.rawArgs"]

            # params breakdown
            self.assertEqual(params_rep.total_mismatched_strings, 6)
            self.assertEqual(params_rep.both_valid_json, 5)
            self.assertEqual(params_rep.non_json_count, 1)
            self.assertEqual(params_rep.formatting_only, 1)
            self.assertEqual(params_rep.key_ordering_only, 0)
            self.assertEqual(params_rep.missing_or_additional_properties, 1)
            self.assertEqual(params_rep.different_array_contents_or_ordering, 1)
            self.assertEqual(params_rep.array_ordering_only, 1)
            self.assertEqual(params_rep.different_scalar_values, 3)  # b03 array elems + b05 + b06
            self.assertEqual(params_rep.non_json_equal_after_line_ending_norm, 1)
            self.assertEqual(params_rep.non_json_equal_after_whitespace_norm, 1)
            self.assertEqual(len(params_rep.samples), 5)  # capped at 5

            # rawArgs breakdown
            self.assertEqual(raw_rep.total_mismatched_strings, 6)
            self.assertEqual(raw_rep.both_valid_json, 3)
            self.assertEqual(raw_rep.non_json_count, 3)
            self.assertEqual(raw_rep.key_ordering_only, 1)
            self.assertEqual(raw_rep.formatting_only, 0)
            self.assertEqual(raw_rep.different_scalar_values, 2)  # b02 + b03
            self.assertEqual(raw_rep.different_array_contents_or_ordering, 1)
            self.assertEqual(raw_rep.array_ordering_only, 0)
            self.assertEqual(raw_rep.non_json_equal_after_trim, 1)
            self.assertIn("$.target_file", raw_rep.nested_path_stats)
            self.assertEqual(len(raw_rep.samples), 5)  # capped at 5

            # Privacy: formatted report must NEVER contain any secret values
            formatted = diagnostics.format_diagnostic_report(report)
            self.assertIn("$.toolFormerData.params", formatted)
            self.assertIn("$.toolFormerData.rawArgs", formatted)
            self.assertIn("$.target_file", formatted)
            for secret in (
                "SECRET_FMT",
                "SECRET_ORDER",
                "SECRET_PATH_A",
                "SECRET_ARG_1",
                "SECRET_RAW_LINE1",
                "SECRET_TRIM_ONLY",
                "SECRET_V1",
            ):
                self.assertNotIn(secret, formatted)


class TestAuthoritativeReplace(unittest.TestCase):
    """Tests for opt-in --replace-existing authoritative replacement workflow."""

    def test_replace_existing_removes_stale_records_preserves_shared_blobs_and_updates_sidebar(self):
        cid = "12121212-1212-1212-1212-121212121212"
        other_cid = "34343434-3434-3434-3434-343434343434"
        shared_blob_hex = "ee" * 32
        new_blob_hex = "ff" * 32
        src_proj = "/home/ubuntu/Projects/Aneeq/one-auction/faisal"
        tgt_proj = "/Users/aneeqkhurram007/Projects/Aneeq/one-auction-view/faisal"

        with TempCursorEnv() as env:
            ws_dir = env.create_workspace("macwshash01", tgt_proj, migrated=True)

            # Seed existing diverged local conversation + stale records + shared blobs + other chat
            with db.CursorDB(env.global_db) as cdb:
                cdb.write_batch([
                    (f"composerData:{cid}", json.dumps({"composerId": cid, "name": "Old Mac Title", "lastUpdatedAt": 1000, "fullConversationHeadersOnly": []})),
                    (f"bubbleId:{cid}:b1", json.dumps({"text": "old conflicting b1"})),
                    (f"bubbleId:{cid}:b_stale", json.dumps({"text": "stale local bubble"})),
                    (f"checkpointId:{cid}:cp_stale", json.dumps({"files": []})),
                    (f"messageRequestContext:{cid}:ctx_stale", json.dumps({"stale": True})),
                    ("composer.content.existing_shared_hash", "preserve-this-content-blob"),
                    (f"agentKv:blob:{shared_blob_hex}", b"preserve-this-agent-blob"),
                    (f"composerData:{other_cid}", json.dumps({"composerId": other_cid, "name": "Other Chat"})),
                    (f"bubbleId:{other_cid}:b_other", json.dumps({"text": "untouched"})),
                ])
                # Pre-existing stale global header entry
                cdb.write_json(
                    "composer.composerHeaders",
                    {
                        "allComposers": [
                            {
                                "type": "head",
                                "composerId": cid,
                                "name": "Old Mac Title",
                                "lastUpdatedAt": 1000,
                                "workspaceIdentifier": {"id": "stale_ws_hash"},
                            }
                        ]
                    },
                    table="ItemTable",
                )

            snap = _base_snapshot(
                composer_id=cid,
                name="Authoritative WSL Title",
                headers=[],
                bubbles={
                    "b1": {"text": "new wsl b1", "uri": {"scheme": "vscode-remote", "authority": "wsl+ubuntu", "path": f"{src_proj}/main.py", "external": f"vscode-remote://wsl%2Bubuntu{src_proj}/main.py"}},
                    "b2": {"text": "new wsl b2"},
                },
                checkpoints={"cp1": {"files": [{"uri": {"path": f"{src_proj}/main.py"}}]}},
                message_contexts={"ctx1": {"attached": f"{src_proj}/README.md"}},
                content_blobs={"new_hash": "new-content-blob"},
                agent_blobs={new_blob_hex: base64.b64encode(b"\x01\x02\x03\x04").decode("ascii")},
                source_path=src_proj,
            )
            snap["composerData"]["workspaceIdentifier"] = {"id": "wsl_ws_hash", "uri": {"scheme": "vscode-remote", "authority": "wsl+ubuntu", "path": src_proj}}
            snap["composerData"]["lastUpdatedAt"] = 9999
            snap_path = env.write_snapshot(snap, f"{cid}.json.gz")

            # Default import (replace_existing=False) MUST still refuse diverged chat untouched
            self.assertFalse(importer.import_snapshot(snap_path, tgt_proj, target_workspace_dir=ws_dir))
            with db.CursorDB(env.global_db) as cdb:
                self.assertIsNotNone(cdb.get_json(f"bubbleId:{cid}:b_stale"))

            # Opt-in replace_existing=True atomically replaces per-composer records
            self.assertTrue(
                importer.import_snapshot(
                    snap_path, tgt_proj, target_workspace_dir=ws_dir, replace_existing=True
                )
            )

            with db.CursorDB(env.global_db) as cdb:
                # Identifiers preserved, exact counts, zero stale keys
                self.assertEqual(sorted(cdb.list_keys(f"bubbleId:{cid}:")), [f"bubbleId:{cid}:b1", f"bubbleId:{cid}:b2"])
                self.assertEqual(cdb.list_keys(f"checkpointId:{cid}:"), [f"checkpointId:{cid}:cp1"])
                self.assertEqual(cdb.list_keys(f"messageRequestContext:{cid}:"), [f"messageRequestContext:{cid}:ctx1"])

                # composerData.workspaceIdentifier recalculated for destination macOS workspace
                cd = cdb.get_json(f"composerData:{cid}")
                self.assertEqual(cd["composerId"], cid)
                self.assertEqual(cd["workspaceIdentifier"]["id"], "macwshash01")
                self.assertEqual(cd["workspaceIdentifier"]["uri"]["scheme"], "file")
                self.assertEqual(cd["workspaceIdentifier"]["uri"]["fsPath"], tgt_proj)

                # vscode-remote URI inside bubble converted to valid local file:// URI
                b1 = cdb.get_json(f"bubbleId:{cid}:b1")
                self.assertEqual(b1["uri"]["scheme"], "file")
                self.assertNotIn("authority", b1["uri"])
                self.assertEqual(b1["uri"]["external"], f"file://{tgt_proj}/main.py")

                # Shared blobs preserved + new blobs written byte-for-byte
                self.assertEqual(cdb.get_disk_kv("composer.content.existing_shared_hash"), "preserve-this-content-blob")
                self.assertEqual(cdb.get_disk_kv("composer.content.new_hash"), "new-content-blob")
                self.assertEqual(cdb.get_item_binary(f"agentKv:blob:{shared_blob_hex}", table="cursorDiskKV"), b"preserve-this-agent-blob")
                self.assertEqual(cdb.get_item_binary(f"agentKv:blob:{new_blob_hex}", table="cursorDiskKV"), b"\x01\x02\x03\x04")

                # Unrelated conversation completely untouched
                self.assertEqual(cdb.get_json(f"bubbleId:{other_cid}:b_other"), {"text": "untouched"})

                # Global sidebar header refreshed in-place (not duplicated!)
                headers = cdb.get_json("composer.composerHeaders", table="ItemTable")
                matching = [c for c in headers["allComposers"] if c.get("composerId") == cid]
                self.assertEqual(len(matching), 1)
                self.assertEqual(matching[0]["name"], "Authoritative WSL Title")
                self.assertEqual(matching[0]["lastUpdatedAt"], 9999)
                self.assertEqual(matching[0]["workspaceIdentifier"]["id"], "macwshash01")

    def test_replace_existing_updates_cursor_2x_workspace_all_composers(self):
        cid = "56565656-5656-5656-5656-565656565656"
        tgt_proj = "/Users/dev/legacy-proj"
        with TempCursorEnv() as env:
            ws_dir = env.create_workspace("ws2x", tgt_proj, migrated=False)
            with db.CursorDB(ws_dir / "state.vscdb") as wcdb:
                wcdb.write_json(
                    "composer.composerData",
                    {
                        "allComposers": [{"composerId": cid, "name": "Stale 2x Name", "lastUpdatedAt": 1}],
                        "selectedComposerIds": [cid],
                    },
                    table="ItemTable",
                )
            snap = _base_snapshot(composer_id=cid, name="Updated 2x Name", bubbles={"b1": {"text": "hi"}}, source_path=tgt_proj)
            snap["composerData"]["lastUpdatedAt"] = 5555
            p = env.write_snapshot(snap, f"{cid}.json.gz")
            self.assertTrue(importer.import_snapshot(p, tgt_proj, target_workspace_dir=ws_dir, replace_existing=True))

            with db.CursorDB(ws_dir / "state.vscdb") as wcdb:
                ws_data = wcdb.get_json("composer.composerData", table="ItemTable")
                matching = [c for c in ws_data["allComposers"] if c.get("composerId") == cid]
                self.assertEqual(len(matching), 1)
                self.assertEqual(matching[0]["name"], "Updated 2x Name")
                self.assertEqual(matching[0]["lastUpdatedAt"], 5555)

    def test_replace_composer_records_rollback_on_mid_transaction_error(self):
        cid = "78787878-7878-7878-7878-787878787878"
        with TempCursorEnv() as env:
            with db.CursorDB(env.global_db) as cdb:
                cdb.write_batch([
                    (f"composerData:{cid}", json.dumps({"composerId": cid, "name": "Keep Me"})),
                    (f"bubbleId:{cid}:b_orig", json.dumps({"text": "original"})),
                ])

            # Passing an invalid value (dict instead of str/bytes) triggers sqlite3.InterfaceError
            # during executemany AFTER DELETE statements have run -> rollback must restore original rows!
            with db.CursorDB(env.global_db) as cdb:
                with self.assertRaises(sqlite3.ProgrammingError):
                    cdb.replace_composer_records(cid, [(f"composerData:{cid}", {"unserializable": True})])

            with db.CursorDB(env.global_db) as cdb:
                self.assertEqual(cdb.get_json(f"composerData:{cid}"), {"composerId": cid, "name": "Keep Me"})
                self.assertEqual(cdb.get_json(f"bubbleId:{cid}:b_orig"), {"text": "original"})

    def test_delete_keys_by_prefix_escapes_sqlite_wildcards(self):
        with TempCursorEnv() as env:
            with db.CursorDB(env.global_db) as cdb:
                cdb.write_batch([
                    ("bubbleId:task-toolu_123:b1", json.dumps({"text": "delete me"})),
                    ("bubbleId:task-tooluX123:b1", json.dumps({"text": "must survive"})),
                ])
            with db.CursorDB(env.global_db) as cdb:
                deleted = cdb.delete_keys_by_prefix("bubbleId:task-toolu_123:")
                self.assertEqual(deleted, 1)
            with db.CursorDB(env.global_db) as cdb:
                self.assertIsNone(cdb.get_json("bubbleId:task-toolu_123:b1"))
                self.assertEqual(cdb.get_json("bubbleId:task-tooluX123:b1"), {"text": "must survive"})

    def test_replace_existing_backs_up_conflicting_transcript_and_replaces_atomically(self):
        cid = "90909090-9090-9090-9090-909090909090"
        tgt_proj = "/Users/dev/transcript-proj"
        sanitized = paths.sanitize_project_path(tgt_proj)

        with TempCursorEnv() as env:
            ws_dir = env.create_workspace("wstr", tgt_proj)
            transcript_dir = env.projects_dir / sanitized / "agent-transcripts"
            transcript_dir.mkdir(parents=True, exist_ok=True)
            t_file = transcript_dir / f"{cid}.txt"
            t_file.write_text("OLD MAC TRANSCRIPT", encoding="utf-8")

            snap = _base_snapshot(
                composer_id=cid,
                bubbles={"b1": {"text": "hi"}},
                transcript="NEW WSL TRANSCRIPT",
                source_path=tgt_proj,
            )
            p = env.write_snapshot(snap, f"{cid}.json.gz")

            # replace_existing=True backs up old transcript and writes new one
            self.assertTrue(
                importer.import_snapshot(p, tgt_proj, target_workspace_dir=ws_dir, replace_existing=True)
            )
            self.assertEqual(t_file.read_text(encoding="utf-8"), "NEW WSL TRANSCRIPT")
            backups = list(transcript_dir.glob(f"{cid}.txt.backup_*"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_text(encoding="utf-8"), "OLD MAC TRANSCRIPT")

    def test_cmd_import_file_enforces_running_process_check_and_detects_grok_build(self):
        with TempCursorEnv() as env:
            snap = _base_snapshot(composer_id="abababab-abab-abab-abab-abababababab", bubbles={"b1": {"text": "hi"}})
            p = env.write_snapshot(snap, "one.json.gz")

            # Verify is_cursor_running detects Grok Build.app on macOS
            fake_ps = mock.Mock(returncode=0, stdout="/Applications/Grok Build.app/Contents/MacOS/Grok Build\n")
            with mock.patch("subprocess.run", return_value=fake_ps):
                self.assertTrue(importer.is_cursor_running())

            # Verify cmd_import --file aborts with SystemExit(1) when app is running and --force is False
            args = mock.Mock(
                all=False,
                file=str(p),
                project="/tmp/proj",
                workspace=None,
                force=False,
                replace_existing=True,
                sandbox_root=None,
                preflight=False,
            )
            with mock.patch.object(cli, "is_cursor_running", return_value=True):
                with self.assertRaises(SystemExit) as cm:
                    cli.cmd_import(args)
                self.assertEqual(cm.exception.code, 1)


class TestSandboxAndPreflight(unittest.TestCase):
    """Tests for explicit opt-in --sandbox-root isolation and read-only --preflight."""

    def _make_sandbox_tree(
        self,
        root: Path,
        ws_hash: str,
        project_path: str,
        create_transcript_dir: bool = True,
    ) -> tuple[Path, Path, Path]:
        global_dir = root / "User" / "globalStorage"
        ws_dir = root / "User" / "workspaceStorage" / ws_hash
        global_dir.mkdir(parents=True, exist_ok=True)
        ws_dir.mkdir(parents=True, exist_ok=True)

        global_db = global_dir / "state.vscdb"
        _create_empty_vscdb(global_db)

        ws_db = ws_dir / "state.vscdb"
        _create_empty_vscdb(ws_db)
        (ws_dir / "workspace.json").write_text(
            json.dumps({"folder": f"file://{project_path}"}), encoding="utf-8"
        )
        with db.CursorDB(ws_db) as wcdb:
            wcdb.write_json(
                "composer.composerData",
                {"selectedComposerIds": [], "hasMigratedComposerData": True},
                table="ItemTable",
            )

        sanitized = paths.sanitize_project_path(project_path)
        t_dir = root / ".cursor" / "projects" / sanitized / "agent-transcripts"
        if create_transcript_dir:
            t_dir.mkdir(parents=True, exist_ok=True)
        return global_db, ws_dir, t_dir

    def test_sandbox_redirects_all_storage_and_transcript_paths_with_no_home_fallback(self):
        cid = "13131313-1313-1313-1313-131313131313"
        project_path = "/Users/dev/sandbox-app"

        with tempfile.TemporaryDirectory(prefix="cursaves-sb-") as tmp:
            tmp_path = Path(tmp)
            sandbox = tmp_path / "sandbox"
            fake_home = tmp_path / "real_home"
            sandbox.mkdir()
            fake_home.mkdir()

            # Create a decoy transcript in "real" home that MUST NOT be touched
            sanitized = paths.sanitize_project_path(project_path)
            decoy_t_dir = fake_home / ".cursor" / "projects" / sanitized / "agent-transcripts"
            decoy_t_dir.mkdir(parents=True)
            decoy_t_file = decoy_t_dir / f"{cid}.txt"
            decoy_t_file.write_text("REAL HOME TRANSCRIPT", encoding="utf-8")

            global_db, ws_dir, sb_t_dir = self._make_sandbox_tree(
                sandbox, "sbhash001", project_path, create_transcript_dir=True
            )
            sb_t_file = sb_t_dir / f"{cid}.txt"
            sb_t_file.write_text("OLD SANDBOX TRANSCRIPT", encoding="utf-8")

            snap = _base_snapshot(
                composer_id=cid,
                name="Sandbox Chat",
                bubbles={"b1": {"text": "sandbox msg"}},
                transcript="NEW SANDBOX TRANSCRIPT",
                source_path=project_path,
            )
            snap_path = tmp_path / f"{cid}.json.gz"
            with gzip.open(snap_path, "wt", encoding="utf-8") as f:
                json.dump(snap, f)

            # Even with Path.home() pointing to fake_home and is_cursor_running() == True,
            # --sandbox-root runs cleanly without --force and never touches fake_home.
            args = mock.Mock(
                all=False,
                file=str(snap_path),
                project=project_path,
                workspace="sbhash001",
                force=False,
                replace_existing=True,
                sandbox_root=str(sandbox),
                preflight=False,
            )
            with mock.patch("pathlib.Path.home", return_value=fake_home), mock.patch.object(
                cli, "is_cursor_running", return_value=True
            ):
                cli.cmd_import(args)

            # Verify sandbox DB + backups + transcript were written inside sandbox
            with db.CursorDB(global_db) as cdb:
                self.assertEqual(cdb.get_json(f"bubbleId:{cid}:b1"), {"text": "sandbox msg"})
            self.assertTrue(list(global_db.parent.glob("state.backup_*.vscdb")))
            self.assertTrue(list(ws_dir.glob("state.backup_*.vscdb")))
            self.assertEqual(sb_t_file.read_text(encoding="utf-8"), "NEW SANDBOX TRANSCRIPT")
            self.assertEqual(len(list(sb_t_dir.glob(f"{cid}.txt.backup_*"))), 1)

            # Decoy real home was completely untouched
            self.assertEqual(decoy_t_file.read_text(encoding="utf-8"), "REAL HOME TRANSCRIPT")
            self.assertEqual(list(decoy_t_dir.glob(f"{cid}.txt.backup_*")), [])

    def test_sandbox_missing_user_dir_never_falls_back_to_real_home(self):
        with tempfile.TemporaryDirectory(prefix="cursaves-sb-empty-") as tmp:
            empty_sandbox = Path(tmp) / "empty_sb"
            empty_sandbox.mkdir()
            with paths.sandbox_context(empty_sandbox):
                with self.assertRaises(paths.SandboxViolationError):
                    paths.get_cursor_user_dir()

    def test_sandbox_missing_workspace_fails_closed_and_preflight_creates_nothing(self):
        cid = "14141414-1414-1414-1414-141414141414"
        with tempfile.TemporaryDirectory(prefix="cursaves-sb-nows-") as tmp:
            tmp_path = Path(tmp)
            sandbox = tmp_path / "sandbox"
            (sandbox / "User" / "globalStorage").mkdir(parents=True)
            (sandbox / "User" / "workspaceStorage").mkdir(parents=True)
            _create_empty_vscdb(sandbox / "User" / "globalStorage" / "state.vscdb")

            snap = _base_snapshot(composer_id=cid, bubbles={"b1": {"text": "hi"}}, source_path="/Users/dev/missing")
            snap_path = tmp_path / f"{cid}.json.gz"
            with gzip.open(snap_path, "wt", encoding="utf-8") as f:
                json.dump(snap, f)

            with paths.sandbox_context(sandbox):
                # Read-only preflight fails closed and creates zero directories/files
                report = importer.preflight_import(snap_path, "/Users/dev/missing", replace_existing=True)
                self.assertFalse(report["ok"])
                self.assertEqual(list((sandbox / "User" / "workspaceStorage").iterdir()), [])
                self.assertFalse((sandbox / ".cursor").exists())

                # import_snapshot also fails closed without creating a random workspace
                ok = importer.import_snapshot(snap_path, "/Users/dev/missing", replace_existing=True)
                self.assertFalse(ok)
                self.assertEqual(list((sandbox / "User" / "workspaceStorage").iterdir()), [])

    def test_sandbox_prevents_symlink_escapes_for_db_workspace_and_transcripts(self):
        cid = "15151515-1515-1515-1515-151515151515"
        project_path = "/Users/dev/symlink-app"

        with tempfile.TemporaryDirectory(prefix="cursaves-sb-sym-") as tmp:
            tmp_path = Path(tmp)
            outside = tmp_path / "outside"
            outside.mkdir()
            outside_db = outside / "real_state.vscdb"
            _create_empty_vscdb(outside_db)
            outside_t_dir = outside / "real_transcripts"
            outside_t_dir.mkdir()
            outside_t_file = outside_t_dir / f"{cid}.txt"
            outside_t_file.write_text("DO NOT TOUCH", encoding="utf-8")

            snap = _base_snapshot(
                composer_id=cid,
                bubbles={"b1": {"text": "payload"}},
                transcript="INCOMING",
                source_path=project_path,
            )
            snap_path = tmp_path / f"{cid}.json.gz"
            with gzip.open(snap_path, "wt", encoding="utf-8") as f:
                json.dump(snap, f)

            # Case A: symlinked global DB pointing outside sandbox
            sb_a = tmp_path / "sb_a"
            (sb_a / "User" / "globalStorage").mkdir(parents=True)
            (sb_a / "User" / "workspaceStorage").mkdir(parents=True)
            os.symlink(outside_db, sb_a / "User" / "globalStorage" / "state.vscdb")
            with paths.sandbox_context(sb_a):
                with self.assertRaises(paths.SandboxViolationError):
                    paths.get_global_db_path()

            # Case B: symlinked transcript directory pointing outside sandbox
            sb_b = tmp_path / "sb_b"
            self._make_sandbox_tree(sb_b, "ws_sym", project_path, create_transcript_dir=False)
            sanitized = paths.sanitize_project_path(project_path)
            proj_parent = sb_b / ".cursor" / "projects" / sanitized
            proj_parent.mkdir(parents=True)
            os.symlink(outside_t_dir, proj_parent / "agent-transcripts")
            with paths.sandbox_context(sb_b):
                report = importer.preflight_import(
                    snap_path, project_path, target_workspace_dir=sb_b / "User" / "workspaceStorage" / "ws_sym"
                )
                self.assertFalse(report["ok"])
                with self.assertRaises(paths.SandboxViolationError):
                    importer.import_snapshot(
                        snap_path,
                        project_path,
                        target_workspace_dir=sb_b / "User" / "workspaceStorage" / "ws_sym",
                        replace_existing=True,
                    )
            self.assertEqual(outside_t_file.read_text(encoding="utf-8"), "DO NOT TOUCH")

            # Case C: symlinked workspace directory pointing outside sandbox
            sb_c = tmp_path / "sb_c"
            (sb_c / "User" / "globalStorage").mkdir(parents=True)
            (sb_c / "User" / "workspaceStorage").mkdir(parents=True)
            _create_empty_vscdb(sb_c / "User" / "globalStorage" / "state.vscdb")
            outside_ws = outside / "outside_ws"
            outside_ws.mkdir()
            _create_empty_vscdb(outside_ws / "state.vscdb")
            (outside_ws / "workspace.json").write_text(
                json.dumps({"folder": f"file://{project_path}"}), encoding="utf-8"
            )
            os.symlink(outside_ws, sb_c / "User" / "workspaceStorage" / "ws_escape")
            with paths.sandbox_context(sb_c):
                with self.assertRaises(paths.SandboxViolationError):
                    paths.resolve_workspace_in_storage("ws_escape")

    def test_sandbox_backup_and_pruning_containment_blocks_outside_unlink(self):
        with tempfile.TemporaryDirectory(prefix="cursaves-sb-bak-") as tmp:
            tmp_path = Path(tmp)
            sandbox = tmp_path / "sandbox"
            outside = tmp_path / "outside"
            outside.mkdir()
            outside_victim = outside / "victim.vscdb"
            outside_victim.write_bytes(b"IMPORTANT OUTSIDE FILE")

            global_db, _, _ = self._make_sandbox_tree(sandbox, "wsbak", "/Users/dev/bak")

            # Create 2 normal older backups + 1 oldest symlink pointing outside sandbox
            for idx, ts in enumerate(("20250101_000001", "20250101_000002")):
                b = global_db.parent / f"state.backup_{ts}.vscdb"
                b.write_bytes(b"old-backup")
                os.utime(b, (1000 + idx, 1000 + idx))

            evil_stale = global_db.parent / "state.backup_20240101_000000.vscdb"
            os.symlink(outside_victim, evil_stale)
            os.utime(evil_stale, (500, 500), follow_symlinks=False)

            with paths.sandbox_context(sandbox):
                with self.assertRaises(paths.SandboxViolationError):
                    db.backup_db(global_db, keep=2)

            # The outside victim file MUST still exist intact
            self.assertTrue(outside_victim.exists())
            self.assertEqual(outside_victim.read_bytes(), b"IMPORTANT OUTSIDE FILE")

    def test_preflight_cli_is_read_only_and_default_non_sandbox_unchanged(self):
        cid = "16161616-1616-1616-1616-161616161616"
        project_path = "/Users/dev/preflight-app"

        with tempfile.TemporaryDirectory(prefix="cursaves-pf-") as tmp:
            tmp_path = Path(tmp)
            sandbox = tmp_path / "sandbox"
            global_db, ws_dir, _ = self._make_sandbox_tree(
                sandbox, "wspf001", project_path, create_transcript_dir=False
            )

            snap = _base_snapshot(composer_id=cid, bubbles={"b1": {"text": "pf"}}, source_path=project_path)
            snap_path = tmp_path / f"{cid}.json.gz"
            with gzip.open(snap_path, "wt", encoding="utf-8") as f:
                json.dump(snap, f)

            before_files = sorted(str(p.relative_to(sandbox)) for p in sandbox.rglob("*"))
            args = mock.Mock(
                all=False,
                file=str(snap_path),
                project=project_path,
                workspace="wspf001",
                force=False,
                replace_existing=True,
                sandbox_root=str(sandbox),
                preflight=True,
            )
            cli.cmd_import(args)
            after_files = sorted(str(p.relative_to(sandbox)) for p in sandbox.rglob("*"))

            # Zero files or directories created during --preflight
            self.assertEqual(before_files, after_files)
            with db.CursorDB(global_db) as cdb:
                self.assertIsNone(cdb.get_json(f"composerData:{cid}"))

            # Verify sandbox context cleaned up and default non-sandbox state is None
            self.assertIsNone(paths.get_sandbox_root())

    @staticmethod
    def _sha256(p: Path) -> str:
        return hashlib.sha256(p.read_bytes()).hexdigest()

    def test_all_with_sandbox_root_is_rejected_before_any_filesystem_access(self):
        with tempfile.TemporaryDirectory(prefix="cursaves-sb-all-") as tmp:
            tmp_path = Path(tmp)
            sandbox = tmp_path / "sandbox"
            sandbox.mkdir()
            fake_home = tmp_path / "fake_home"
            fake_home.mkdir()

            # Both execution and --preflight must reject --all --sandbox-root immediately
            for preflight_flag in (False, True):
                args = mock.Mock(
                    all=True,
                    file=None,
                    project="/Users/dev/app",
                    workspace=None,
                    force=False,
                    replace_existing=False,
                    sandbox_root=str(sandbox),
                    preflight=preflight_flag,
                )
                with mock.patch("pathlib.Path.home", return_value=fake_home), mock.patch.object(
                    paths, "get_snapshots_dir", side_effect=AssertionError("must not touch snapshots dir")
                ):
                    with self.assertRaises(SystemExit) as cm:
                        cli.cmd_import(args)
                    self.assertEqual(cm.exception.code, 1)

            # Direct API calls under sandbox_context also fail closed immediately
            with paths.sandbox_context(sandbox):
                with mock.patch.object(
                    paths, "get_snapshots_dir", side_effect=AssertionError("must not touch snapshots dir")
                ):
                    with self.assertRaises(paths.SandboxViolationError):
                        importer.import_all_snapshots("/Users/dev/app")
                    with self.assertRaises(paths.SandboxViolationError):
                        importer.import_from_snapshot_dir(tmp_path, "/Users/dev/app")

            self.assertFalse((fake_home / ".cursaves").exists())
            self.assertEqual(list(sandbox.iterdir()), [])

    def test_sandbox_requires_regular_workspace_json_in_preflight_and_import(self):
        cid = "17171717-1717-1717-1717-171717171717"
        project_path = "/Users/dev/no-meta"

        with tempfile.TemporaryDirectory(prefix="cursaves-sb-nometa-") as tmp:
            tmp_path = Path(tmp)
            sandbox = tmp_path / "sandbox"
            global_db, ws_dir, _ = self._make_sandbox_tree(
                sandbox, "wsnometa", project_path, create_transcript_dir=False
            )
            # Remove workspace.json
            (ws_dir / "workspace.json").unlink()

            snap = _base_snapshot(composer_id=cid, bubbles={"b1": {"text": "hi"}}, source_path=project_path)
            snap_path = tmp_path / f"{cid}.json.gz"
            with gzip.open(snap_path, "wt", encoding="utf-8") as f:
                json.dump(snap, f)

            with paths.sandbox_context(sandbox):
                report = importer.preflight_import(
                    snap_path, project_path, target_workspace_dir=ws_dir, replace_existing=True
                )
                self.assertFalse(report["ok"])
                self.assertFalse((ws_dir / "workspace.json").exists())

                ok = importer.import_snapshot(
                    snap_path, project_path, target_workspace_dir=ws_dir, replace_existing=True
                )
                self.assertFalse(ok)
                self.assertFalse((ws_dir / "workspace.json").exists())

    def test_sandbox_immutability_on_diverged_refusal_malformed_and_sql_failure(self):
        cid = "18181818-1818-1818-1818-181818181818"
        project_path = "/Users/dev/immut-app"

        with tempfile.TemporaryDirectory(prefix="cursaves-sb-immut-") as tmp:
            tmp_path = Path(tmp)
            sandbox = tmp_path / "sandbox"
            global_db, ws_dir, t_dir = self._make_sandbox_tree(
                sandbox, "wsimmut", project_path, create_transcript_dir=True
            )
            ws_db = ws_dir / "state.vscdb"
            ws_meta = ws_dir / "workspace.json"
            t_file = t_dir / f"{cid}.txt"
            t_file.write_text("ORIGINAL SANDBOX TRANSCRIPT", encoding="utf-8")

            # Seed existing diverged conversation in global DB
            with db.CursorDB(global_db) as cdb:
                cdb.write_batch([
                    (f"composerData:{cid}", json.dumps({"composerId": cid, "name": "Local Chat", "fullConversationHeadersOnly": []})),
                    (f"bubbleId:{cid}:b1", json.dumps({"text": "local version of b1"})),
                    (f"bubbleId:{cid}:b_local", json.dumps({"text": "local only bubble"})),
                ])

            def snapshot_hashes():
                return (
                    self._sha256(global_db),
                    self._sha256(ws_db),
                    self._sha256(ws_meta),
                    self._sha256(t_file),
                    sorted(str(p.relative_to(sandbox)) for p in sandbox.rglob("*")),
                )

            baseline = snapshot_hashes()

            # 1. Divergent snapshot with replace_existing=False must refuse with zero mutations or backups
            div_snap = _base_snapshot(
                composer_id=cid,
                name="Incoming Diverged",
                bubbles={"b1": {"text": "incoming conflicting b1"}, "b_inc": {"text": "incoming only"}},
                transcript="INCOMING TRANSCRIPT",
                source_path=project_path,
            )
            div_path = tmp_path / f"{cid}.json.gz"
            with gzip.open(div_path, "wt", encoding="utf-8") as f:
                json.dump(div_snap, f)

            args = mock.Mock(
                all=False,
                file=str(div_path),
                project=project_path,
                workspace="wsimmut",
                force=False,
                replace_existing=False,
                sandbox_root=str(sandbox),
                preflight=False,
            )
            with self.assertRaises(SystemExit) as cm:
                cli.cmd_import(args)
            self.assertEqual(cm.exception.code, 1)
            self.assertEqual(snapshot_hashes(), baseline)

            # 2a. Malformed JSON snapshot leaves all sandbox files byte-for-byte unchanged
            bad_json = tmp_path / "bad.json"
            bad_json.write_text("{not valid json", encoding="utf-8")
            with paths.sandbox_context(sandbox):
                self.assertFalse(
                    importer.import_snapshot(bad_json, project_path, target_workspace_dir=ws_dir, replace_existing=True)
                )
            self.assertEqual(snapshot_hashes(), baseline)

            # 2b. Invalid base64 agent blob leaves all sandbox files byte-for-byte unchanged
            bad_blob_snap = _base_snapshot(
                composer_id=cid,
                bubbles={"b1": {"text": "ok"}},
                agent_blobs={"aa" * 32: "!!!not-base64!!!"},
                source_path=project_path,
            )
            bad_blob_path = tmp_path / "bad_blob.json.gz"
            with gzip.open(bad_blob_path, "wt", encoding="utf-8") as f:
                json.dump(bad_blob_snap, f)
            with paths.sandbox_context(sandbox):
                self.assertFalse(
                    importer.import_snapshot(bad_blob_path, project_path, target_workspace_dir=ws_dir, replace_existing=True)
                )
            self.assertEqual(snapshot_hashes(), baseline)

            # 3. Simulated SQLite transaction failure rolls back DB and does NOT prematurely touch transcript
            def failing_replace(self_cdb, composer_id_arg, items, table="cursorDiskKV"):
                conn = self_cdb._get_write_conn()
                conn.execute("BEGIN")
                conn.execute(f"DELETE FROM {table} WHERE key = ?", (f"composerData:{composer_id_arg}",))
                conn.rollback()
                raise sqlite3.OperationalError("simulated disk full")

            with paths.sandbox_context(sandbox):
                with mock.patch.object(db.CursorDB, "replace_composer_records", failing_replace):
                    self.assertFalse(
                        importer.import_snapshot(
                            div_path,
                            project_path,
                            target_workspace_dir=ws_dir,
                            skip_backup=True,
                            replace_existing=True,
                        )
                    )
            with db.CursorDB(global_db) as cdb:
                self.assertEqual(cdb.get_json(f"bubbleId:{cid}:b1"), {"text": "local version of b1"})
                self.assertEqual(cdb.get_json(f"bubbleId:{cid}:b_local"), {"text": "local only bubble"})
            self.assertEqual(t_file.read_text(encoding="utf-8"), "ORIGINAL SANDBOX TRANSCRIPT")
            self.assertEqual(list(t_dir.glob(f"{cid}.txt.backup_*")), [])

    def test_preflight_on_populated_wal_dbs_leaves_all_hashes_and_sidecars_unchanged(self):
        cid = "19191919-1919-1919-1919-191919191919"
        project_path = "/Users/dev/wal-preflight"

        with tempfile.TemporaryDirectory(prefix="cursaves-sb-wal-") as tmp:
            tmp_path = Path(tmp)
            sandbox = tmp_path / "sandbox"
            global_db, ws_dir, t_dir = self._make_sandbox_tree(
                sandbox, "wswal", project_path, create_transcript_dir=True
            )
            t_file = t_dir / f"{cid}.txt"
            t_file.write_text("EXISTING TRANSCRIPT", encoding="utf-8")

            # Enable WAL mode and leave an active WAL file on global_db
            conn = sqlite3.connect(str(global_db))
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                "INSERT OR REPLACE INTO cursorDiskKV (key, value) VALUES (?, ?)",
                (f"composerData:{cid}", json.dumps({"composerId": cid, "name": "WAL Chat", "fullConversationHeadersOnly": []})),
            )
            conn.execute(
                "INSERT OR REPLACE INTO cursorDiskKV (key, value) VALUES (?, ?)",
                (f"bubbleId:{cid}:b1", json.dumps({"text": "wal row"})),
            )
            conn.commit()
            # Keep connection open briefly while capturing WAL/SHM if created, then close
            conn.close()

            snap = _base_snapshot(composer_id=cid, bubbles={"b1": {"text": "other"}}, source_path=project_path)
            snap_path = tmp_path / f"{cid}.json.gz"
            with gzip.open(snap_path, "wt", encoding="utf-8") as f:
                json.dump(snap, f)

            def full_tree_hashes():
                return {
                    str(p.relative_to(sandbox)): self._sha256(p)
                    for p in sorted(sandbox.rglob("*"))
                    if p.is_file()
                }

            before = full_tree_hashes()
            args = mock.Mock(
                all=False,
                file=str(snap_path),
                project=project_path,
                workspace="wswal",
                force=False,
                replace_existing=True,
                sandbox_root=str(sandbox),
                preflight=True,
            )
            cli.cmd_import(args)
            after = full_tree_hashes()
            self.assertEqual(before, after)

    def test_sandbox_rejects_wal_shm_user_dotcursor_and_workspace_json_symlinks(self):
        cid = "20202020-2020-2020-2020-202020202020"
        project_path = "/Users/dev/sym-extra"

        with tempfile.TemporaryDirectory(prefix="cursaves-sb-sym2-") as tmp:
            tmp_path = Path(tmp)
            outside = tmp_path / "outside"
            outside.mkdir()
            outside_wal = outside / "outside.wal"
            outside_wal.write_bytes(b"WAL-SENTINEL")
            outside_shm = outside / "outside.shm"
            outside_shm.write_bytes(b"SHM-SENTINEL")
            outside_user = outside / "outside_user"
            outside_user.mkdir()
            outside_dotcursor = outside / "outside_dotcursor"
            outside_dotcursor.mkdir()
            outside_ws_json = outside / "outside_workspace.json"
            outside_ws_json.write_text(json.dumps({"folder": f"file://{project_path}"}), encoding="utf-8")

            snap = _base_snapshot(composer_id=cid, bubbles={"b1": {"text": "x"}}, source_path=project_path)
            snap_path = tmp_path / f"{cid}.json.gz"
            with gzip.open(snap_path, "wt", encoding="utf-8") as f:
                json.dump(snap, f)

            # 1. state.vscdb-wal symlink outside sandbox
            sb_wal = tmp_path / "sb_wal"
            gdb, wsd, _ = self._make_sandbox_tree(sb_wal, "ws1", project_path, create_transcript_dir=False)
            os.symlink(outside_wal, gdb.parent / "state.vscdb-wal")
            with paths.sandbox_context(sb_wal):
                report = importer.preflight_import(snap_path, project_path, target_workspace_dir=wsd)
                self.assertFalse(report["ok"])
                with self.assertRaises(paths.SandboxViolationError):
                    importer.import_snapshot(snap_path, project_path, target_workspace_dir=wsd, replace_existing=True)
            self.assertEqual(outside_wal.read_bytes(), b"WAL-SENTINEL")

            # 2. state.vscdb-shm symlink outside sandbox
            sb_shm = tmp_path / "sb_shm"
            gdb2, wsd2, _ = self._make_sandbox_tree(sb_shm, "ws2", project_path, create_transcript_dir=False)
            os.symlink(outside_shm, gdb2.parent / "state.vscdb-shm")
            with paths.sandbox_context(sb_shm):
                report = importer.preflight_import(snap_path, project_path, target_workspace_dir=wsd2)
                self.assertFalse(report["ok"])
                with self.assertRaises(paths.SandboxViolationError):
                    importer.import_snapshot(snap_path, project_path, target_workspace_dir=wsd2, replace_existing=True)
            self.assertEqual(outside_shm.read_bytes(), b"SHM-SENTINEL")

            # 3. User/ symlink outside sandbox
            sb_user = tmp_path / "sb_user"
            sb_user.mkdir()
            os.symlink(outside_user, sb_user / "User")
            with paths.sandbox_context(sb_user):
                with self.assertRaises(paths.SandboxViolationError):
                    paths.get_cursor_user_dir()

            # 4. .cursor/ symlink outside sandbox
            sb_dc = tmp_path / "sb_dc"
            self._make_sandbox_tree(sb_dc, "ws4", project_path, create_transcript_dir=False)
            os.symlink(outside_dotcursor, sb_dc / ".cursor")
            with paths.sandbox_context(sb_dc):
                with self.assertRaises(paths.SandboxViolationError):
                    paths.get_cursor_projects_dir()

            # 5. workspace.json symlink outside sandbox
            sb_wj = tmp_path / "sb_wj"
            _, wsd5, _ = self._make_sandbox_tree(sb_wj, "ws5", project_path, create_transcript_dir=False)
            (wsd5 / "workspace.json").unlink()
            os.symlink(outside_ws_json, wsd5 / "workspace.json")
            with paths.sandbox_context(sb_wj):
                report = importer.preflight_import(snap_path, project_path, target_workspace_dir=wsd5)
                self.assertFalse(report["ok"])
                with self.assertRaises(paths.SandboxViolationError):
                    importer.import_snapshot(snap_path, project_path, target_workspace_dir=wsd5, replace_existing=True)
            self.assertEqual(outside_ws_json.read_text(encoding="utf-8"), json.dumps({"folder": f"file://{project_path}"}))

    def test_cursor_db_read_copy_is_query_only_and_cleans_up_on_close_and_error(self):
        with tempfile.TemporaryDirectory(prefix="cursaves-rc-") as tmp:
            db_path = Path(tmp) / "state.vscdb"
            _create_empty_vscdb(db_path)

            # Query-only enforcement and cleanup on close
            cdb = db.CursorDB(db_path)
            conn = cdb._ensure_read_copy()
            tmp_dir = cdb._tmp_path.parent
            self.assertTrue(tmp_dir.exists())
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("INSERT INTO ItemTable (key, value) VALUES ('k', 'v')")
            cdb.close()
            self.assertFalse(tmp_dir.exists())

            # Cleanup on error during _ensure_read_copy
            created_dirs: list[str] = []
            orig_mkdtemp = tempfile.mkdtemp

            def track_mkdtemp(*args, **kwargs):
                d = orig_mkdtemp(*args, **kwargs)
                created_dirs.append(d)
                return d

            cdb2 = db.CursorDB(db_path)
            with mock.patch("tempfile.mkdtemp", side_effect=track_mkdtemp), mock.patch(
                "shutil.copy2", side_effect=OSError("simulated copy failure")
            ):
                with self.assertRaises(OSError):
                    cdb2._ensure_read_copy()
            self.assertEqual(len(created_dirs), 1)
            self.assertFalse(Path(created_dirs[0]).exists())


    def test_list_all_workspaces_sandbox_symlink_isolation(self):
        project_path = "/Users/dev/list-ws-app"

        with tempfile.TemporaryDirectory(prefix="cursaves-lws-") as tmp:
            tmp_path = Path(tmp)
            outside = tmp_path / "outside"
            outside.mkdir()
            outside_ws = outside / "outside_ws"
            outside_ws.mkdir()
            outside_ws_json = outside_ws / "workspace.json"
            outside_ws_json.write_text(
                json.dumps({"folder": f"file://{project_path}"}), encoding="utf-8"
            )
            _create_empty_vscdb(outside_ws / "state.vscdb")

            # 1. Normal workspace inside sandbox resolves successfully
            sb_ok = tmp_path / "sb_ok"
            self._make_sandbox_tree(sb_ok, "ws_normal", project_path, create_transcript_dir=False)
            with paths.sandbox_context(sb_ok):
                found = paths.list_all_workspaces()
                self.assertEqual(len(found), 1)
                self.assertEqual(found[0]["workspace_dir"].name, "ws_normal")
                self.assertEqual(found[0]["path"], project_path)

            # 2. Workspace directory symlink pointing outside sandbox raises SandboxViolationError
            sb_ws_sym = tmp_path / "sb_ws_sym"
            (sb_ws_sym / "User" / "globalStorage").mkdir(parents=True)
            (sb_ws_sym / "User" / "workspaceStorage").mkdir(parents=True)
            os.symlink(outside_ws, sb_ws_sym / "User" / "workspaceStorage" / "ws_link")
            with paths.sandbox_context(sb_ws_sym):
                with self.assertRaises(paths.SandboxViolationError):
                    paths.list_all_workspaces()

            # 3. workspace.json symlink pointing outside sandbox raises SandboxViolationError before reading
            sb_json_sym = tmp_path / "sb_json_sym"
            _, ws_dir, _ = self._make_sandbox_tree(
                sb_json_sym, "ws_json_link", project_path, create_transcript_dir=False
            )
            (ws_dir / "workspace.json").unlink()
            os.symlink(outside_ws_json, ws_dir / "workspace.json")
            with paths.sandbox_context(sb_json_sym):
                with self.assertRaises(paths.SandboxViolationError):
                    paths.list_all_workspaces()


class TestBackupDBIntegrity(unittest.TestCase):
    """Tests for SQLite online backup API integrity in db.backup_db()."""

    def test_wal_mode_committed_data_backed_up_standalone_without_sidecars(self):
        with tempfile.TemporaryDirectory(prefix="cursaves-bak-wal-") as tmp:
            db_path = Path(tmp) / "state.vscdb"
            _create_empty_vscdb(db_path)

            # Open in WAL mode and commit data while keeping the writer connection open
            writer = sqlite3.connect(str(db_path))
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute(
                "INSERT INTO cursorDiskKV (key, value) VALUES (?, ?)",
                ("composerData:wal-cid", json.dumps({"composerId": "wal-cid", "name": "WAL Data"})),
            )
            writer.commit()

            try:
                backup_path = db.backup_db(db_path, keep=2)
            finally:
                writer.close()

            # Standalone backup: no -wal or -shm files created for the backup
            self.assertTrue(backup_path.exists())
            self.assertFalse((backup_path.parent / (backup_path.name + "-wal")).exists())
            self.assertFalse((backup_path.parent / (backup_path.name + "-shm")).exists())

            # Independently recoverable after source connection closes
            conn = sqlite3.connect(str(backup_path))
            try:
                self.assertEqual(conn.execute("PRAGMA quick_check").fetchall(), [("ok",)])
                row = conn.execute(
                    "SELECT value FROM cursorDiskKV WHERE key = ?", ("composerData:wal-cid",)
                ).fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(json.loads(row[0])["name"], "WAL Data")
            finally:
                conn.close()

    def test_backup_verification_failure_cleans_up_incomplete_file_and_preserves_old_backups(self):
        with tempfile.TemporaryDirectory(prefix="cursaves-bak-fail-") as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "state.vscdb"
            _create_empty_vscdb(db_path)

            # Seed 2 existing backups that must NOT be pruned when a new backup fails
            old1 = tmp_path / "state.backup_20250101_000001_000000.vscdb"
            old2 = tmp_path / "state.backup_20250101_000002_000000.vscdb"
            old1.write_bytes(b"old1")
            old2.write_bytes(b"old2")

            orig_connect = sqlite3.connect
            call_count = {"n": 0}

            class _FakeBadVerifyConn:
                def execute(self, sql, *args, **kwargs):
                    cur = mock.Mock()
                    cur.fetchall.return_value = [("corrupt page 1",)]
                    return cur

                def close(self):
                    pass

            def fake_connect(*args, **kwargs):
                call_count["n"] += 1
                # 1st connect = src_conn, 2nd = dst_conn, 3rd = verify_conn
                if call_count["n"] == 3:
                    return _FakeBadVerifyConn()
                return orig_connect(*args, **kwargs)

            with mock.patch("sqlite3.connect", side_effect=fake_connect):
                with self.assertRaises(RuntimeError):
                    db.backup_db(db_path, keep=2)

            # Incomplete destination file removed; old backups preserved; original DB intact
            backups = sorted(p.name for p in tmp_path.glob("state.backup_*.vscdb"))
            self.assertEqual(backups, [old1.name, old2.name])
            self.assertTrue(db_path.exists())

    def test_backup_filename_collision_handling_and_retention_pruning(self):
        with tempfile.TemporaryDirectory(prefix="cursaves-bak-col-") as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "state.vscdb"
            _create_empty_vscdb(db_path)

            # Force identical timestamp to verify exclusive collision suffixing (_1, _2)
            class _FixedDatetime:
                @classmethod
                def now(cls):
                    class _T:
                        def strftime(self, fmt):
                            return "20261214_210000_123456"
                    return _T()

            with mock.patch("datetime.datetime", _FixedDatetime):
                b1 = db.backup_db(db_path, keep=5)
                b2 = db.backup_db(db_path, keep=5)
                b3 = db.backup_db(db_path, keep=2)

            self.assertNotEqual(b1.name, b2.name)
            self.assertNotEqual(b2.name, b3.name)
            # After keep=2 on the 3rd verified backup, exactly 2 backups remain
            remaining = list(tmp_path.glob("state.backup_*.vscdb"))
            self.assertEqual(len(remaining), 2)

    def test_backup_db_enforces_sandbox_containment(self):
        with tempfile.TemporaryDirectory(prefix="cursaves-bak-sb-") as tmp:
            tmp_path = Path(tmp)
            sandbox = tmp_path / "sandbox"
            outside = tmp_path / "outside"
            (sandbox / "User" / "globalStorage").mkdir(parents=True)
            outside.mkdir()
            outside_db = outside / "real.vscdb"
            _create_empty_vscdb(outside_db)

            link_db = sandbox / "User" / "globalStorage" / "state.vscdb"
            os.symlink(outside_db, link_db)

            with paths.sandbox_context(sandbox):
                with self.assertRaises(paths.SandboxViolationError):
                    db.backup_db(link_db)

            self.assertEqual(list((sandbox / "User" / "globalStorage").glob("state.backup_*.vscdb")), [])
            self.assertEqual(list(outside.glob("*.backup_*")), [])

    def test_backup_db_validates_keep_and_handles_uri_special_chars(self):
        with tempfile.TemporaryDirectory(prefix="cursaves-bak-uri-") as tmp:
            # Directory containing spaces, '#', and '?' to exercise URI encoding
            special_dir = Path(tmp) / "Application Support" / "My #1? Dir"
            special_dir.mkdir(parents=True)
            db_path = special_dir / "state.vscdb"
            _create_empty_vscdb(db_path)

            with db.CursorDB(db_path) as cdb:
                cdb.write_json("composerData:uri-test", {"name": "URI Special Chars"})

            # Negative and zero keep values must be rejected without creating backups
            for bad_keep in (-2, -1, 0, False):
                with self.assertRaises(ValueError):
                    db.backup_db(db_path, keep=bad_keep)
            self.assertEqual(list(special_dir.glob("state.backup_*.vscdb")), [])

            # Valid backup with special characters in path succeeds and passes quick_check
            backup_path = db.backup_db(db_path, keep=1)
            self.assertTrue(backup_path.exists())
            conn = sqlite3.connect(str(backup_path))
            try:
                self.assertEqual(conn.execute("PRAGMA quick_check").fetchall(), [("ok",)])
                row = conn.execute(
                    "SELECT value FROM cursorDiskKV WHERE key = ?", ("composerData:uri-test",)
                ).fetchone()
                self.assertEqual(json.loads(row[0])["name"], "URI Special Chars")
            finally:
                conn.close()


class TestComposerConvHeadersSync(unittest.TestCase):
    """Regression tests for composerConvHeaders:{composerId}:{chunk} cache synchronization."""

    def test_missing_headers_added_conservatively_existing_metadata_preserved_and_idempotent(self):
        cid = "21212121-2121-2121-2121-212121212121"
        other_cid = "22222222-2222-2222-2222-222222222222"
        proj = "/Users/dev/conv-headers-app"

        with TempCursorEnv() as env:
            ws_dir = env.create_workspace("wsch01", proj, migrated=True)
            existing_b1_header = {
                "bubbleId": "b1",
                "type": 1,
                "serverBubbleId": "srv-1",
                "grouping": {"groupId": "g-keep"},
                "contentHeightHint": 142,
                "customMeta": "preserve-me",
            }
            with db.CursorDB(env.global_db) as cdb:
                cdb.write_batch([
                    (f"composerData:{cid}", json.dumps({"composerId": cid, "name": "Chat", "fullConversationHeadersOnly": []})),
                    (f"bubbleId:{cid}:b1", json.dumps({"type": 1, "text": "hello"})),
                    (f"composerConvHeaders:{cid}:0000", json.dumps([existing_b1_header])),
                    # Unrelated conversation chunk that must remain untouched
                    (f"composerConvHeaders:{other_cid}:0000", json.dumps([{"bubbleId": "other-b1", "type": 1}])),
                ])

            # Ordinary import (incoming_newer: adds b2 and b3 without --replace-existing)
            snap = _base_snapshot(
                composer_id=cid,
                name="Chat",
                headers=[],
                bubbles={
                    "b1": {"type": 1, "text": "hello"},
                    "b2": {
                        "type": 2,
                        "serverBubbleId": "srv-2",
                        "createdAt": "2026-12-14T10:00:00Z",
                        "startedAtMs": 1700000001000,
                        "completedAtMs": 1700000002000,
                        "text": "reply",
                    },
                    "b3": {"text": "missing type falls back to safe default 2"},
                },
                source_path=proj,
            )
            snap_path = env.write_snapshot(snap, f"{cid}.json.gz")
            self.assertTrue(importer.import_snapshot(snap_path, proj, target_workspace_dir=ws_dir))

            with db.CursorDB(env.global_db) as cdb:
                chunk0 = cdb.get_json(f"composerConvHeaders:{cid}:0000")
                self.assertEqual(len(chunk0), 3)
                # Existing entry and all its UI metadata preserved verbatim
                self.assertEqual(chunk0[0], existing_b1_header)
                # Missing entry b2 generated conservatively without invented UI metadata
                self.assertEqual(
                    chunk0[1],
                    {
                        "bubbleId": "b2",
                        "type": 2,
                        "serverBubbleId": "srv-2",
                        "createdAt": "2026-12-14T10:00:00Z",
                        "startedAtMs": 1700000001000,
                        "completedAtMs": 1700000002000,
                    },
                )
                self.assertNotIn("grouping", chunk0[1])
                self.assertNotIn("contentHeightHint", chunk0[1])
                # Missing entry b3 uses documented default type=2 and no invented fields
                self.assertEqual(chunk0[2], {"bubbleId": "b3", "type": 2})
                # Unrelated conversation chunk untouched
                self.assertEqual(
                    cdb.get_json(f"composerConvHeaders:{other_cid}:0000"),
                    [{"bubbleId": "other-b1", "type": 1}],
                )

            # Repeated import (idempotency & duplicate prevention)
            added, deleted = importer._sync_composer_conv_headers(
                env.global_db, cid, snap["bubbleEntries"], snap["composerData"], replace_existing=False
            )
            self.assertEqual((added, deleted), (0, 0))
            self.assertTrue(
                importer.import_snapshot(snap_path, proj, target_workspace_dir=ws_dir, replace_existing=True)
            )
            with db.CursorDB(env.global_db) as cdb:
                chunk0_after = cdb.get_json(f"composerConvHeaders:{cid}:0000")
                self.assertEqual(chunk0_after, chunk0)

    def test_chunk_boundaries_255_256_257_multiple_chunks_and_zero_pad_preservation(self):
        cid = "23232323-2323-2323-2323-232323232323"
        with TempCursorEnv() as env:
            # Verify boundaries 255 -> 1 chunk, 256 -> 1 chunk, 257 -> 2 chunks, 520 -> 3 chunks
            for count, expected_lengths in (
                (255, [255]),
                (256, [256]),
                (257, [256, 1]),
                (520, [256, 256, 8]),
            ):
                bubbles = {
                    f"b-{i:04d}": {"type": 1 if i % 2 == 0 else 2, "startedAtMs": 1000 + i}
                    for i in range(count)
                }
                importer._sync_composer_conv_headers(
                    env.global_db, cid, bubbles, replace_existing=True
                )
                with db.CursorDB(env.global_db) as cdb:
                    keys = sorted(cdb.list_keys(f"composerConvHeaders:{cid}:"))
                    self.assertEqual(
                        keys,
                        [f"composerConvHeaders:{cid}:{idx:06d}" for idx in range(len(expected_lengths))],
                    )
                    actual_lengths = [len(cdb.get_json(k)) for k in keys]
                    self.assertEqual(actual_lengths, expected_lengths)

            # Verify existing 6-digit zero-padding width is preserved when already present
            cid6 = "24242424-2424-2424-2424-242424242424"
            with db.CursorDB(env.global_db) as cdb:
                cdb.write_json(f"composerConvHeaders:{cid6}:000000", [{"bubbleId": "b-0000", "type": 1}])
            bubbles_257 = {f"b-{i:04d}": {"type": 2, "startedAtMs": 2000 + i} for i in range(257)}
            importer._sync_composer_conv_headers(env.global_db, cid6, bubbles_257, replace_existing=True)
            with db.CursorDB(env.global_db) as cdb:
                keys6 = sorted(cdb.list_keys(f"composerConvHeaders:{cid6}:"))
                self.assertEqual(
                    keys6,
                    [f"composerConvHeaders:{cid6}:000000", f"composerConvHeaders:{cid6}:000001"],
                )

    def test_obsolete_trailing_chunks_removed_only_for_target_conversation(self):
        cid = "25252525-2525-2525-2525-252525252525"
        other_cid = "26262626-2626-2626-2626-262626262626"
        proj = "/Users/dev/trailing-chunks"

        with TempCursorEnv() as env:
            ws_dir = env.create_workspace("wstc01", proj, migrated=True)
            # Seed 3 sparse chunks (0000, 0001, 0002) for target cid + 3 chunks for other_cid
            with db.CursorDB(env.global_db) as cdb:
                cdb.write_batch([
                    (f"composerData:{cid}", json.dumps({"composerId": cid, "name": "Shrink", "fullConversationHeadersOnly": []})),
                    (f"bubbleId:{cid}:b1", json.dumps({"type": 1})),
                    (f"bubbleId:{cid}:b_stale", json.dumps({"type": 2})),
                    (f"composerConvHeaders:{cid}:0000", json.dumps([{"bubbleId": "b1", "type": 1, "contentHeightHint": 99}])),
                    (f"composerConvHeaders:{cid}:0001", json.dumps([{"bubbleId": "b_stale", "type": 2}])),
                    (f"composerConvHeaders:{cid}:0002", json.dumps([{"bubbleId": "b_stale2", "type": 2}])),
                    (f"composerConvHeaders:{other_cid}:0000", json.dumps([{"bubbleId": "o0", "type": 1}])),
                    (f"composerConvHeaders:{other_cid}:0001", json.dumps([{"bubbleId": "o1", "type": 2}])),
                    (f"composerConvHeaders:{other_cid}:0002", json.dumps([{"bubbleId": "o2", "type": 2}])),
                ])

            snap = _base_snapshot(
                composer_id=cid,
                name="Shrink",
                headers=[],
                bubbles={"b1": {"type": 1}, "b2": {"type": 2}},
                source_path=proj,
            )
            p = env.write_snapshot(snap, f"{cid}.json.gz")

            # Diverged under replace_existing=False must refuse and leave chunks untouched
            self.assertFalse(importer.import_snapshot(p, proj, target_workspace_dir=ws_dir, replace_existing=False))
            with db.CursorDB(env.global_db) as cdb:
                self.assertEqual(len(cdb.list_keys(f"composerConvHeaders:{cid}:")), 3)

            # Under replace_existing=True, stale entries pruned and obsolete chunks 0001/0002 deleted
            self.assertTrue(importer.import_snapshot(p, proj, target_workspace_dir=ws_dir, replace_existing=True))
            with db.CursorDB(env.global_db) as cdb:
                self.assertEqual(
                    cdb.list_keys(f"composerConvHeaders:{cid}:"),
                    [f"composerConvHeaders:{cid}:0000"],
                )
                chunk0 = cdb.get_json(f"composerConvHeaders:{cid}:0000")
                self.assertEqual(chunk0[0], {"bubbleId": "b1", "type": 1, "contentHeightHint": 99})
                self.assertEqual(chunk0[1], {"bubbleId": "b2", "type": 2})
                # Other conversation's chunks completely untouched
                self.assertEqual(len(cdb.list_keys(f"composerConvHeaders:{other_cid}:")), 3)

    def test_conv_headers_transaction_rollback_on_failure(self):
        cid = "27272727-2727-2727-2727-272727272727"
        with TempCursorEnv() as env:
            orig_c0 = [{"bubbleId": "b1", "type": 1}]
            orig_c1 = [{"bubbleId": "b2", "type": 2}]
            with db.CursorDB(env.global_db) as cdb:
                cdb.write_batch([
                    (f"composerConvHeaders:{cid}:0000", json.dumps(orig_c0)),
                    (f"composerConvHeaders:{cid}:0001", json.dumps(orig_c1)),
                ])

            # Passing an unserializable value in write_items triggers ProgrammingError mid-transaction
            with db.CursorDB(env.global_db) as cdb:
                with self.assertRaises(sqlite3.ProgrammingError):
                    cdb.write_and_delete_batch(
                        [(f"composerConvHeaders:{cid}:0000", {"bad": True})],
                        [f"composerConvHeaders:{cid}:0001"],
                        table="cursorDiskKV",
                    )

            # Both original chunks must remain intact after rollback
            with db.CursorDB(env.global_db) as cdb:
                self.assertEqual(cdb.get_json(f"composerConvHeaders:{cid}:0000"), orig_c0)
                self.assertEqual(cdb.get_json(f"composerConvHeaders:{cid}:0001"), orig_c1)

    def test_conv_headers_sync_respects_sandbox_isolation(self):
        cid = "28282828-2828-2828-2828-282828282828"
        proj = "/Users/dev/sb-conv-headers"

        with tempfile.TemporaryDirectory(prefix="cursaves-sb-ch-") as tmp:
            tmp_path = Path(tmp)
            sandbox = tmp_path / "sandbox"
            global_dir = sandbox / "User" / "globalStorage"
            ws_dir = sandbox / "User" / "workspaceStorage" / "wssbch"
            global_dir.mkdir(parents=True)
            ws_dir.mkdir(parents=True)
            global_db = global_dir / "state.vscdb"
            ws_db = ws_dir / "state.vscdb"
            _create_empty_vscdb(global_db)
            _create_empty_vscdb(ws_db)
            (ws_dir / "workspace.json").write_text(json.dumps({"folder": f"file://{proj}"}), encoding="utf-8")
            with db.CursorDB(ws_db) as wcdb:
                wcdb.write_json("composer.composerData", {"selectedComposerIds": []}, table="ItemTable")
            with db.CursorDB(global_db) as gcdb:
                gcdb.write_json(f"composerConvHeaders:{cid}:0000", [{"bubbleId": "b1", "type": 1, "contentHeightHint": 55}])

            snap = _base_snapshot(
                composer_id=cid,
                bubbles={"b1": {"type": 1}, "b2": {"type": 2, "startedAtMs": 5000}},
                source_path=proj,
            )
            snap_path = tmp_path / f"{cid}.json.gz"
            with gzip.open(snap_path, "wt", encoding="utf-8") as f:
                json.dump(snap, f)

            with paths.sandbox_context(sandbox):
                self.assertTrue(
                    importer.import_snapshot(snap_path, proj, target_workspace_dir=ws_dir, replace_existing=True)
                )

            with db.CursorDB(global_db) as gcdb:
                chunk0 = gcdb.get_json(f"composerConvHeaders:{cid}:0000")
                self.assertEqual(
                    chunk0,
                    [
                        {"bubbleId": "b1", "type": 1, "contentHeightHint": 55},
                        {"bubbleId": "b2", "type": 2, "startedAtMs": 5000},
                    ],
                )

    def test_export_captures_native_conv_headers_sorted_numerically(self):
        cid = "31313131-3131-3131-3131-313131313131"
        proj = "/Users/dev/export-conv-headers"
        with TempCursorEnv() as env:
            with db.CursorDB(env.global_db) as cdb:
                cdb.write_batch([
                    (f"composerData:{cid}", json.dumps({
                        "composerId": cid,
                        "name": "Native Headers",
                        "headerLog": {"generation": 7, "chunkSize": 256, "chunkCount": 3, "count": 3},
                    })),
                    (f"bubbleId:{cid}:b1", json.dumps({"type": 1, "text": "hi"})),
                    (f"bubbleId:{cid}:b2", json.dumps({"type": 2, "text": "hello"})),
                    (f"composerConvHeaders:{cid}:000002", json.dumps([{"bubbleId": "b2", "type": 2, "grouping": "g2"}])),
                    (f"composerConvHeaders:{cid}:000000", json.dumps([{"bubbleId": "b1", "type": 1, "contentHeightHint": 40}])),
                    (f"composerConvHeaders:{cid}:000010", json.dumps([{"bubbleId": "b10", "type": 2}])),
                    (f"composerConvHeaders:{cid}:non_numeric", json.dumps([{"bubbleId": "ignored"}])),
                ])

            snap = export.export_conversation(proj, cid)
            self.assertIsNotNone(snap)
            self.assertEqual(snap["version"], 3)
            self.assertEqual(
                snap["convHeaders"],
                [
                    {"bubbleId": "b1", "type": 1, "contentHeightHint": 40},
                    {"bubbleId": "b2", "type": 2, "grouping": "g2"},
                    {"bubbleId": "b10", "type": 2},
                ],
            )

    def test_install_native_conv_headers_updates_header_log_and_cleans_trailing_chunks(self):
        cid = "32323232-3232-3232-3232-323232323232"
        other_cid = "33333333-3333-3333-3333-333333333333"
        proj = "/Users/dev/native-headers-import"

        with TempCursorEnv() as env:
            ws_dir = env.create_workspace("wsnh01", proj, migrated=True)
            with db.CursorDB(env.global_db) as cdb:
                cdb.write_batch([
                    (f"composerConvHeaders:{cid}:000000", json.dumps([{"bubbleId": "old0"}])),
                    (f"composerConvHeaders:{cid}:000001", json.dumps([{"bubbleId": "old1"}])),
                    (f"composerConvHeaders:{cid}:000002", json.dumps([{"bubbleId": "old2"}])),
                    (f"composerConvHeaders:{other_cid}:000000", json.dumps([{"bubbleId": "keep"}])),
                ])

            # 3 bubbles, but native convHeaders has only 2 entries (source of truth)
            native_headers = [
                {"bubbleId": "b1", "type": 1, "contentHeightHint": 48},
                {"bubbleId": "b2", "type": 2, "grouping": "assistant-1"},
            ]
            snap = _base_snapshot(
                composer_id=cid,
                bubbles={
                    "b1": {"type": 1, "text": "q"},
                    "b2": {"type": 2, "text": "a"},
                    "b3": {"type": 2, "text": "internal"},
                },
                source_path=proj,
            )
            snap["composerData"]["headerLog"] = {
                "generation": 42,
                "chunkSize": 256,
                "chunkCount": 99,
                "count": 999,
            }
            snap["convHeaders"] = native_headers
            snap_path = env.write_snapshot(snap)

            self.assertTrue(
                importer.import_snapshot(snap_path, proj, target_workspace_dir=ws_dir)
            )

            with db.CursorDB(env.global_db) as cdb:
                keys = sorted(cdb.list_keys(f"composerConvHeaders:{cid}:"))
                self.assertEqual(keys, [f"composerConvHeaders:{cid}:000000"])
                self.assertEqual(cdb.get_json(keys[0]), native_headers)
                # Other conversation untouched
                self.assertEqual(
                    cdb.get_json(f"composerConvHeaders:{other_cid}:000000"),
                    [{"bubbleId": "keep"}],
                )
                # headerLog updated in-place preserving generation
                cd = cdb.get_json(f"composerData:{cid}")
                self.assertEqual(
                    cd["headerLog"],
                    {"generation": 42, "chunkSize": 256, "chunkCount": 1, "count": 2},
                )

            # Idempotent on repeated call
            written, deleted = importer._install_native_conv_headers(
                env.global_db, cid, native_headers
            )
            self.assertEqual((written, deleted), (0, 0))


if __name__ == "__main__":
    unittest.main()
