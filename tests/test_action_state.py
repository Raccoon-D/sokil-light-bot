import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import action_state


class PublishTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(temp.name)
        self.repo = Path(temp.name) / "remote.git"
        self.git("init", "--bare", "--initial-branch=main", str(self.repo))
        self.git("clone", "remote.git", "writer")
        os.chdir("writer")
        Path("state.json").write_text("{}")
        Path("subscribers.enc").write_text("original")
        self.git("add", ".")
        self.git("commit", "-m", "initial")
        self.git("push", "origin", "main")
        self.git("clone", "--depth=1", self.repo.as_uri(), "../runner")
        os.chdir("../runner")
        self.git("config", "user.name", "test runner")
        self.git("config", "user.email", "runner@example.org")

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-c", "user.email=writer@example.org", "-c", "user.name=writer", *args],
            text=True
        ).strip()

    def other_commit(self, filename):
        Path("../writer", filename).write_text("newer")
        self.git("-C", "../writer", "add", filename)
        self.git("-C", "../writer", "commit", "-m", "other change")
        self.git("-C", "../writer", "push", "origin", "main")

    @patch.dict(os.environ, BOT_SYNC_STATE="1")
    @patch("action_state.time.sleep")
    def test_code_push_during_run_keeps_both_changes(self, _sleep):
        self.other_commit("notes.txt")
        Path("subscribers.enc").write_text("receipt")
        action_state.publish()
        self.assertEqual(self.git("--git-dir", str(self.repo), "show", "main:subscribers.enc"), "receipt")
        self.assertEqual(self.git("--git-dir", str(self.repo), "show", "main:notes.txt"), "newer")

    @patch.dict(os.environ, BOT_SYNC_STATE="1")
    @patch("action_state.time.sleep")
    def test_stale_receipts_cannot_overwrite_newer_state(self, _sleep):
        self.other_commit("subscribers.enc")
        Path("state.json").write_text('{"last_check_started_at":1}')
        with self.assertRaises(action_state.StateConflict):
            action_state.publish()
        self.assertEqual(self.git("--git-dir", str(self.repo), "show", "main:subscribers.enc"), "newer")
        self.assertEqual(self.git("--git-dir", str(self.repo), "show", "main:state.json"), "{}")
