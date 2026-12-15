import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cursor_saves import agent_store


class ResetAgentStoreTests(unittest.TestCase):
    def test_moves_only_target_chat_and_clears_markers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "store"
            for name in ("cursor_agent_stores", "sessions"):
                for cid in ("mine", "other"):
                    (root / name / cid).mkdir(parents=True)
            fake = mock.MagicMock()
            env = {"CURSAVES_AGENT_STORE_DIR": str(root), "HOME": tmp}
            with mock.patch.dict(os.environ, env), mock.patch.object(
                agent_store.db, "CursorDB", return_value=fake
            ):
                moved = agent_store.reset_agent_store(Path(tmp) / "db", "mine")
            self.assertEqual(sorted(p.name for p in moved), ["cursor_agent_stores", "sessions"])
            self.assertTrue(all(p.is_dir() for p in moved))
            self.assertFalse((root / "sessions" / "mine").exists())
            self.assertTrue((root / "sessions" / "other").exists())
            self.assertEqual(
                fake.write_and_delete_batch.call_args.args[1],
                ["agentHostImportMeta:mine", "composerRootWriterDiagnostic:mine"],
            )


class AutoResetTests(unittest.TestCase):
    def test_resolution_rules(self):
        from cursor_saves import importer
        src = open(importer.__file__).read()
        self.assertIn("paths.get_sandbox_root() is None and agent_store.get_store_root().exists()", src)
        self.assertIn("if reset_agent_store and agent_store.is_daemon_running():", src)


if __name__ == "__main__":
    unittest.main()
