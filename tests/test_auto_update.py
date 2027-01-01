import subprocess
import tempfile
import unittest
from pathlib import Path

from relaymind.dashboard import update_from_github


class AutoUpdateTests(unittest.TestCase):
    def git(self, cwd, *args):
        return subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
            cwd=cwd, check=True, capture_output=True, text=True,
        ).stdout.strip()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.remote = root / "origin.git"
        self.work = root / "work"
        self.other = root / "other"
        self.git(root, "init", "--bare", str(self.remote))
        self.git(root, "init", "-b", "main", str(self.work))
        (self.work / "app.py").write_text("value = 1\n")
        self.git(self.work, "add", "-A")
        self.git(self.work, "commit", "-qm", "start")
        self.git(self.work, "remote", "add", "origin", str(self.remote))
        self.git(self.work, "push", "-qu", "origin", "main")
        self.git(root, "clone", "-q", "-b", "main", str(self.remote), str(self.other))

    def push_change(self, name="change.txt", text="new\n"):
        (self.other / name).write_text(text)
        self.git(self.other, "add", "-A")
        self.git(self.other, "commit", "-qm", "remote change")
        self.git(self.other, "push", "-q", "origin", "main")

    def test_fast_forwards_clean_main_and_ignores_other_branches(self):
        self.assertFalse(update_from_github(self.work))
        self.push_change()
        self.assertTrue(update_from_github(self.work))
        self.assertEqual((self.work / "change.txt").read_text(), "new\n")
        self.assertFalse(update_from_github(self.work))
        self.git(self.work, "checkout", "-qb", "feature")
        self.push_change("another.txt", "other\n")
        self.assertFalse(update_from_github(self.work))
        self.assertFalse((self.work / "another.txt").exists())
        self.assertEqual(self.git(self.work, "branch", "--show-current"), "feature")

    def test_crlf_only_checkout_is_not_treated_as_dirty(self):
        (self.work / "app.py").write_bytes(b"value = 1\r\n")
        self.assertTrue(self.git(self.work, "status", "--porcelain", "--untracked-files=no"))
        self.push_change()
        self.assertTrue(update_from_github(self.work))
        self.assertEqual((self.work / "change.txt").read_text(), "new\n")

    def test_skips_dirty_tree_and_diverged_main(self):
        (self.work / "app.py").write_text("value = 2\n")
        self.push_change()
        self.assertFalse(update_from_github(self.work))
        self.assertEqual((self.work / "app.py").read_text(), "value = 2\n")
        self.assertFalse((self.work / "change.txt").exists())
        self.git(self.work, "checkout", "--", "app.py")
        (self.work / "local.txt").write_text("local\n")
        self.git(self.work, "add", "local.txt")
        self.git(self.work, "commit", "-qm", "local commit")
        self.assertFalse(update_from_github(self.work))
        self.assertFalse((self.work / "change.txt").exists())


if __name__ == "__main__":
    unittest.main()
