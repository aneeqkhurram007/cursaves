import base64
import copy
import gzip
import json
import tempfile
import unittest
from pathlib import Path

from cursor_saves import importer, store


def _field(num, value):
    return bytes([(num << 3) | 2, len(value)]) + value


def _state(turns):
    return "~" + base64.b64encode(b"".join(_field(8, bytes([t]) * 32) for t in turns)).decode()


def _snap(turns, n_bubbles):
    return {
        "version": 3, "composerId": "c1", "projectIdentifier": "proj", "sourceProjectPath": "/p",
        "composerData": {"composerId": "c1", "conversationState": _state(turns)},
        "bubbleEntries": {f"b{i}": {"text": f"m{i}"} for i in range(n_bubbles)},
        "contentBlobs": {}, "checkpoints": {"k": {"x": 1}}, "messageContexts": {},
        "convHeaders": [{"bubbleId": f"b{i}"} for i in range(n_bubbles)],
        "agentBlobs": {("%064x" % i): base64.b64encode(b"blob%d" % i).decode() for i in turns},
        "transcript": None,
    }


class StoreTests(unittest.TestCase):
    def test_round_trip_and_incremental_pack(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = store.Store(Path(tmp))
            first = _snap([1, 2, 3], 50)
            path, s1 = st.save_chat(first)
            self.assertEqual(s1["new_objects"], 51)  # 50 bubbles + 1 checkpoint
            self.assertEqual(st.load_chat(path), {**first, "exportedAt": None, "sourceMachine": None, "sourceHost": None})

            second = _snap([1, 2, 3, 4], 53)
            _, s2 = store.Store(Path(tmp)).save_chat(second)
            self.assertEqual((s2["new_objects"], s2["new_agent_blobs"]), (3, 1))  # only the additions
            self.assertEqual(len(list(Path(tmp, "packs").glob("pack-*.json.gz"))), 2)
            self.assertEqual(store.Store(Path(tmp)).load_chat(path)["bubbleEntries"], second["bubbleEntries"])

    def test_unchanged_resave_writes_no_pack(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = store.Store(Path(tmp))
            st.save_chat(_snap([1], 5))
            _, stats = store.Store(Path(tmp)).save_chat(_snap([1], 5))
            self.assertEqual(stats["packs"], [])
            self.assertEqual(len(list(Path(tmp, "packs").glob("pack-*.json.gz"))), 1)

    def test_compare_turns(self):
        a, b = ["1", "2"], ["1", "2", "3"]
        self.assertEqual(store.compare_turns(a, a), "identical")
        self.assertEqual(store.compare_turns(a, b), "remote_ahead")
        self.assertEqual(store.compare_turns(b, a), "local_ahead")
        self.assertEqual(store.compare_turns(["1", "x"], ["1", "y"]), "diverged")
        self.assertEqual(store.conversation_turns(_snap([7, 8], 1)["composerData"]), [("07" * 32), ("08" * 32)])

    def test_missing_object_is_an_error_not_silent(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = store.Store(Path(tmp))
            path, _ = st.save_chat(_snap([1], 3))
            for idx in Path(tmp, "packs").glob("*.idx.json"):
                idx.unlink()
            with self.assertRaises(KeyError):
                store.Store(Path(tmp)).load_chat(path)

    def test_import_reads_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _ = store.Store(Path(tmp)).save_chat(_snap([1, 2], 4))
            snap = importer.read_snapshot_file(path)
            self.assertEqual(len(snap["bubbleEntries"]), 4)
            self.assertEqual(len(snap["agentBlobs"]), 2)


if __name__ == "__main__":
    unittest.main()


class PackSplitTests(unittest.TestCase):
    def test_large_chats_are_split_into_several_packs(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = store.Store(Path(tmp))
            st.max_pack_raw = 500
            snap = _snap([1, 2], 200)
            path, stats = st.save_chat(snap)
            self.assertGreater(len(stats["packs"]), 3)
            again = store.Store(Path(tmp)).load_chat(path)
            self.assertEqual(again["bubbleEntries"], snap["bubbleEntries"])
            self.assertEqual(again["agentBlobs"], snap["agentBlobs"])
