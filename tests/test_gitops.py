import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from compcommand.core import Bridge, BridgeError
from compcommand.gitops import git_diff, git_status, GIT

@unittest.skipUnless(Path(GIT).is_file(), "Git is unavailable")
class GitOpsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.root = self.home / "project"
        self.root.mkdir()
        self.private = self.home / "private"
        self.private.mkdir(mode=0o700)
        self.config = self.private / "config.json"
        self.config.write_text(json.dumps({"version": 1, "workspaces": {
            "demo": {"root": str(self.root), "writable": False, "tasks": {}}}}))
        self.config.chmod(0o600)
        self.b = Bridge(self.config)
        self.git("init", "-b", "main")
        self.git("config", "user.email", "tests@example.invalid")
        self.git("config", "user.name", "Tests")

    def git(self, *args):
        return subprocess.run([GIT, "-C", str(self.root), *args], check=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout

    def initial_commit(self):
        (self.root / "tracked.txt").write_text("before\n")
        self.git("add", "tracked.txt")
        self.git("commit", "-m", "initial")

    def test_clean_staged_working_and_untracked(self):
        self.initial_commit()
        clean = git_status(self.b, "demo")
        self.assertEqual(clean["branch"], "main")
        self.assertEqual(clean["changes"], [])
        self.assertFalse(clean["truncated"])
        (self.root / "tracked.txt").write_text("staged\n")
        self.git("add", "tracked.txt")
        (self.root / "tracked.txt").write_text("working\n")
        (self.root / "new.txt").write_text("new\n")
        result = git_status(self.b, "demo")
        self.assertEqual(result["changes"], [
            {"path": "new.txt", "staged": None, "working": "untracked"},
            {"path": "tracked.txt", "staged": "modified", "working": "modified"}])
        self.assertIn("-before\n+staged", git_diff(self.b, "demo", "tracked.txt", True)["diff"])
        self.assertIn("-staged\n+working", git_diff(self.b, "demo", "tracked.txt")["diff"])

    def test_unborn_and_detached(self):
        result = git_status(self.b, "demo")
        self.assertEqual(result["branch"], "main")
        self.assertIsNone(result["head"])
        (self.root / "added.txt").write_text("added\n")
        self.git("add", "added.txt")
        self.assertIn("+added", git_diff(self.b, "demo", "added.txt", True)["diff"])
        self.git("commit", "-m", "first")
        self.git("checkout", "--detach")
        self.assertTrue(git_status(self.b, "demo")["detached"])

    def test_no_protected_names_or_contents(self):
        self.initial_commit()
        for path in (".env", "secret.pem", "token.txt"):
            (self.root / path).write_text("TOP-SECRET")
        self.git("add", "-f", ".env", "secret.pem", "token.txt")
        self.git("commit", "-m", "protected test fixture")
        (self.root / ".env").write_text("NEW-SECRET")
        result = git_status(self.b, "demo")
        self.assertNotIn(".env", json.dumps(result))
        self.assertNotIn("secret.pem", json.dumps(result))
        self.assertNotIn("token.txt", json.dumps(result))
        for path in (".env", "secret.pem", "token.txt", "../other", "/etc/passwd"):
            with self.subTest(path=path), self.assertRaises(BridgeError):
                git_diff(self.b, "demo", path)

    def test_ignore_symlink_and_hardlink(self):
        self.initial_commit()
        (self.root / ".gitignore").write_text("ignored.txt\n")
        (self.root / "ignored.txt").write_text("ignored")
        outside = self.home / "private.txt"
        outside.write_text("outside secret")
        os.symlink(outside, self.root / "link.txt")
        os.link(outside, self.root / "hard.txt")
        result = git_status(self.b, "demo")
        for name in (".gitignore", "ignored.txt", "link.txt", "hard.txt", "outside secret"):
            self.assertNotIn(name, json.dumps(result))
        (self.root / "tracked.txt").unlink()
        os.symlink(outside, self.root / "tracked.txt")
        for staged in (True, False):
            with self.assertRaises(BridgeError):
                git_diff(self.b, "demo", "tracked.txt", staged)

    def test_filters_and_external_diff_never_invoked(self):
        self.initial_commit()
        marker = self.home / "unsafe-marker"
        trigger = f"touch {marker}; cat"
        self.git("config", "filter.attack.clean", trigger)
        self.git("config", "diff.external", f"touch {marker}")
        self.git("config", "core.fsmonitor", f"touch {marker}")
        (self.root / ".gitattributes").write_text("*.txt filter=attack diff=attack\n")
        (self.root / "tracked.txt").write_text("new\n")
        result = git_status(self.b, "demo")
        self.assertIn("modified", json.dumps(result))
        self.assertIn("+new", git_diff(self.b, "demo", "tracked.txt")["diff"])
        self.assertFalse(marker.exists())

    def test_repo_config_includes_and_env_not_loaded(self):
        self.initial_commit()
        with (self.root / ".git" / "config").open("a") as f:
            f.write("[include]\npath = /not-a-real-config\n[remote \"origin\"]\nurl = https://private-credential@example.invalid\n")
        result = git_status(self.b, "demo")
        self.assertEqual(result["changes"], [])
        self.assertNotIn("private-credential", json.dumps(result))

    def test_refuses_alternates_and_git_pointer(self):
        self.initial_commit()
        alternates = self.root / ".git" / "objects" / "info" / "alternates"
        alternates.write_text(str(self.home / "elsewhere"))
        with self.assertRaises(BridgeError):
            git_status(self.b, "demo")
        alternates.unlink()
        self.root.joinpath(".git").rename(self.home / "external-git")
        (self.root / ".git").write_text(f"gitdir: {self.home / 'external-git'}\n")
        with self.assertRaises(BridgeError):
            git_status(self.b, "demo")

    def test_object_symlink_refused_and_packed_repo(self):
        self.initial_commit()
        self.git("gc")
        self.assertEqual(git_status(self.b, "demo")["changes"], [])
        os.symlink(self.home, self.root / ".git" / "objects" / "info" / "outside")
        with self.assertRaises(BridgeError):
            git_status(self.b, "demo")

    def test_binary_and_oversized_diff(self):
        self.initial_commit()
        (self.root / "tracked.txt").write_bytes(b"\x00abc")
        with self.assertRaises(BridgeError):
            git_diff(self.b, "demo", "tracked.txt")
        (self.root / "tracked.txt").write_bytes(b"x" * (129 * 1024))
        with self.assertRaises(BridgeError):
            git_diff(self.b, "demo", "tracked.txt")

if __name__ == "__main__":
    unittest.main()
