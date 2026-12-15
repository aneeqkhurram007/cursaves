import tempfile
import unittest
from pathlib import Path

from cursor_saves import store, store_sync
from test_store import _snap


def _named(turns, n, name="Chat"):
    s = _snap(turns, n)
    s["composerData"]["name"] = name
    return s


class PushDecisionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.st = store.Store(Path(self.tmp.name))
        self.asked = []

    def tearDown(self):
        self.tmp.cleanup()

    def ask(self, answer):
        def _ask(prompt, policy):
            self.asked.append(prompt)
            return answer
        return _ask

    def test_fast_forward_needs_no_question(self):
        store_sync.push_chats(self.st, [_named([1, 2], 3)], ask=self.ask(store_sync.KEEP_THEIRS))
        r = store_sync.push_chats(self.st, [_named([1, 2, 3], 4)], ask=self.ask(store_sync.KEEP_THEIRS))
        self.assertEqual((r["stored"], self.asked), (["c1"], []))

    def test_conflict_keep_leaves_stored_copy(self):
        store_sync.push_chats(self.st, [_named([1, 2], 3)], ask=self.ask(None))
        r = store_sync.push_chats(self.st, [_named([1, 9], 3)], ask=self.ask(store_sync.KEEP_THEIRS))
        self.assertEqual((r["kept"], len(self.asked)), (["c1"], 1))
        path = self.st.root / "chats/proj/c1.json.gz"
        self.assertEqual(store.Store(Path(self.tmp.name)).load_chat(path)["composerData"]["conversationState"],
                         _named([1, 2], 3)["composerData"]["conversationState"])

    def test_conflict_replace_overwrites(self):
        store_sync.push_chats(self.st, [_named([1, 2], 3)], ask=self.ask(None))
        r = store_sync.push_chats(self.st, [_named([1, 9], 3)], ask=self.ask(store_sync.TAKE_MINE))
        self.assertEqual(r["stored"], ["c1"])

    def test_older_snapshot_than_stored_is_a_conflict(self):
        store_sync.push_chats(self.st, [_named([1, 2, 3], 3)], ask=self.ask(None))
        r = store_sync.push_chats(self.st, [_named([1, 2], 3)], ask=self.ask(store_sync.KEEP_THEIRS))
        self.assertEqual((r["kept"], len(self.asked)), (["c1"], 1))

    def test_identical_is_unchanged(self):
        store_sync.push_chats(self.st, [_named([1], 3)], ask=self.ask(None))
        r = store_sync.push_chats(self.st, [_named([1], 3)], ask=self.ask(None))
        self.assertEqual(r["unchanged"], ["c1"])


class PullDecisionTests(unittest.TestCase):
    def test_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = store.Store(Path(tmp))
            for cid, turns in (("c1", [1, 2, 3]), ("c2", [1]), ("c3", [1, 2]), ("c4", [1, 5]), ("c5", [1])):
                s = _named(turns, 2, cid)
                s["composerId"] = cid
                st.save_chat(s)
            hexes = lambda t: [bytes([x]).hex() * 32 for x in t]
            local = {"c1": hexes([1, 2]), "c2": hexes([1]), "c3": hexes([1, 2, 3]), "c4": hexes([1, 6])}
            asked = []
            todo = store_sync.plan_pull(
                st, "proj",
                ask=lambda p, pol: asked.append(p) or store_sync.KEEP_THEIRS,
                turns_of=lambda cid: local.get(cid),
            )
            # c1 behind -> import, c2 same, c3 local ahead, c4 conflict (kept local), c5 new -> import
            self.assertEqual(sorted(n for _, n in todo), ["c1", "c5"])
            self.assertEqual(len(asked), 1)

    def test_take_shared_on_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = store.Store(Path(tmp))
            st.save_chat(_named([1, 5], 2, "x"))
            todo = store_sync.plan_pull(
                st, "proj", ask=lambda p, pol: store_sync.TAKE_MINE,
                turns_of=lambda cid: [bytes([1]).hex() * 32, bytes([6]).hex() * 32],
            )
            self.assertEqual(len(todo), 1)


if __name__ == "__main__":
    unittest.main()
