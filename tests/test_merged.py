"""merged.sh against throwaway repos, with stub `gh` and `sync-box.sh`."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "skills/merged/merged.sh"

GH = """#!/usr/bin/env bash
case "$1 $2" in
  "pr view") [ -n "$STUB_PR" ] && echo "$STUB_PR" || exit 1 ;;
  "pr list") echo "$STUB_MERGED_INTO" ;;
esac
"""
SYNC = """#!/usr/bin/env bash
[ "$1" = --list-submodules ] || echo "SYNCED $1"
"""


class Merged(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        (self.tmp / "bin").mkdir()
        shutil.copy(SCRIPT, self.tmp / "merged.sh")
        for path, text in (("bin/gh", GH), ("sync-box.sh", SYNC)):
            (self.tmp / path).write_text(text)
            (self.tmp / path).chmod(0o755)
        self.env = {
            **os.environ,
            "PATH": f"{self.tmp}/bin:{os.environ['PATH']}",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            **{f"GIT_{r}_{k}": v for r in ("AUTHOR", "COMMITTER")
               for k, v in (("NAME", "t"), ("EMAIL", "t@example.invalid"))},
        }
        self.repo = self.tmp / "clone"
        self.other = self.tmp / "other"
        self.git("init", "-q", "--bare", "-b", "main", "origin.git", cwd=self.tmp)
        self.git("clone", "-q", "origin.git", "other", cwd=self.tmp)
        self.git("switch", "-qc", "main", cwd=self.other)
        self.commit("start")
        self.git("push", "-qu", "origin", "main", cwd=self.other)
        self.git("push", "-q", "origin", "main:project", cwd=self.other)
        self.git("clone", "-q", "origin.git", "clone", cwd=self.tmp)
        self.git("switch", "-qc", "feat")

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.repo, env=self.env,
                              check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, name):
        self.git("commit", "-q", "--allow-empty", "-m", name, cwd=self.other)

    def advance(self, branch):
        """A commit on origin that the clone doesn't have yet."""
        self.git("switch", "-q", branch, cwd=self.other)
        self.commit(f"merge into {branch}")
        self.git("push", "-q", "origin", branch, cwd=self.other)
        return self.git("rev-parse", "HEAD", cwd=self.other)

    def run_script(self, pr="", merged_into=""):
        return subprocess.run([str(self.tmp / "merged.sh"), str(self.repo)],
                              env={**self.env, "STUB_PR": pr, "STUB_MERGED_INTO": merged_into},
                              capture_output=True, text=True)

    def check(self, result, branch, head, feat_kept=False):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git("branch", "--show-current"), branch)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(bool(self.git("branch", "--list", "feat")), feat_kept)
        self.assertIn("SYNCED", result.stdout)

    def test_default_base(self):
        head = self.advance("main")
        self.check(self.run_script("MERGED main"), "main", head)

    def test_project_base(self):
        head = self.advance("project")
        self.check(self.run_script("MERGED project"), "project", head)

    def test_rerun_on_project_base(self):
        self.git("switch", "-q", "project")
        head = self.advance("project")
        self.check(self.run_script(merged_into="40"), "project", head, feat_kept=True)

    def test_base_gone_falls_back_to_default(self):
        self.git("push", "-q", "origin", ":project", cwd=self.other)
        head = self.advance("main")
        result = self.run_script("MERGED project")
        self.check(result, "main", head)
        self.assertIn("no longer on origin", result.stdout)

    def test_unmerged_stops(self):
        for pr in ("OPEN main", "CLOSED main", ""):
            with self.subTest(pr=pr):
                result = self.run_script(pr)
                self.assertEqual(result.returncode, 1)
                self.assertIn("STOP:", result.stdout)
                self.assertNotIn("SYNCED", result.stdout)
                self.assertEqual(self.git("branch", "--show-current"), "feat")


if __name__ == "__main__":
    unittest.main()
