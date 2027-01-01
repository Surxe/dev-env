"""How sync-box.sh names the repo."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "bin/sync-box.sh"


class RepoName(unittest.TestCase):
    """--list-submodules answers by repo name, and touches no other box."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        (self.tmp / "hostname").write_text("#!/bin/sh\necho ethan-debian\n")
        (self.tmp / "hostname").chmod(0o755)
        self.env = {**os.environ, "PATH": f"{self.tmp}:{os.environ['PATH']}"}
        self.repo = self.tmp / "WRFrontiersDB"
        self.worktree = self.tmp / "WRFrontiersDB-wt-x"
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        for args in (["init", "-q", self.repo],
                     ["-C", self.repo, "commit", "-q", "--allow-empty", "-m", "start"],
                     ["-C", self.repo, "worktree", "add", "-q", self.worktree]):
            subprocess.run([*git, *args], check=True, capture_output=True)

    def submodules(self, *args, cwd=None):
        return subprocess.run([str(SCRIPT), "--list-submodules", *args],
                              cwd=cwd or self.tmp, env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def test_worktree_is_its_repo(self):
        for args, cwd in (([str(self.repo)], None), ([str(self.worktree)], None),
                          ([], self.worktree), (["WRFrontiersDB"], None)):
            with self.subTest(args=args, cwd=cwd):
                self.assertEqual(self.submodules(*args, cwd=cwd), "apps/site/vendor/wrf-design")

    def test_other_directories_keep_their_name(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        self.assertEqual(self.submodules(str(plain)), "")

    def test_unknown_option_is_refused(self):
        # "plain" deploys nowhere, so this is harmless even if the check were gone.
        r = subprocess.run([str(SCRIPT), "--dry", "plain"], cwd=self.tmp, env=self.env,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn("STOP: unknown option --dry", r.stdout)


if __name__ == "__main__":
    unittest.main()
