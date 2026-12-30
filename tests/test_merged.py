"""merged.sh against throwaway repos, with stub `gh` and `sync-box.sh`; and
how sync-box.sh names the repo."""

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent / "skills/merged"
SCRIPT = SKILL / "merged.sh"

GH = """#!/usr/bin/env bash
case "$1 $2" in
  "pr view") [ -n "$STUB_PR" ] && echo "$STUB_PR" || exit 1 ;;
  "pr list") echo "$STUB_MERGED_INTO" ;;
esac
"""
SYNC = """#!/usr/bin/env bash
[ "$1" = --list-submodules ] || echo "SYNCED $1"
"""


class Fixture(unittest.TestCase):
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


class Merged(Fixture):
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


class Worktree(Fixture):
    """merged.sh run inside a linked worktree on the PR's branch, `wt`."""

    def setUp(self):
        super().setUp()
        self.git("switch", "-q", "main")
        self.git("branch", "-qD", "feat")
        self.wt = self.tmp / "clone-wt"
        self.git("worktree", "add", "-q", "-b", "wt", str(self.wt))
        self.write("tracked", "1\n")
        self.write(".gitignore", "node_modules/\nWRFrontiersDB-Data\n.astro/\n"
                   "public/slug_map.json\n__pycache__/\n.venv\n*.egg-info\nlocal.cfg\npersonal/\n")
        self.git("add", ".", cwd=self.wt)
        self.git("commit", "-qm", "work", cwd=self.wt)
        self.pr_head = self.git("rev-parse", "wt")
        self.shared = self.tmp / "shared"
        self.shared.mkdir()
        (self.shared / "keep").write_text("shared\n")

    def write(self, path, text="x\n"):
        path = self.wt / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def run_wt(self, base="main", state="MERGED", args=()):
        return subprocess.run([str(self.tmp / "merged.sh"), *args], cwd=self.wt,
                              env={**self.env, "STUB_PR": f"{state} {base} {self.pr_head}"},
                              capture_output=True, text=True)

    def check_removed(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(self.wt.exists())
        self.assertEqual(self.git("branch", "--list", "wt"), "")
        self.assertNotIn("clone-wt", self.git("worktree", "list"))
        self.assertIn(f"SYNCED {self.repo}\n", result.stdout)
        self.assertIn(f"main checkout: {self.repo}\n", result.stdout)

    def check_kept(self, result, reason, kind="STOP:"):
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(kind, result.stdout)
        self.assertNotIn({"STOP:": "CHECK:", "CHECK:": "STOP:"}[kind], result.stdout)
        self.assertIn(reason, result.stdout)
        self.assertNotIn("SYNCED", result.stdout)
        self.assertTrue((self.wt / ".git").exists())
        self.assertNotEqual(self.git("branch", "--list", "wt"), "")

    def test_base_open_in_main_checkout(self):
        self.advance("main")
        before = self.git("rev-parse", "main")
        result = self.run_wt()
        self.check_removed(result)
        self.assertIn("main is checked out in", result.stdout)
        self.assertEqual(self.git("rev-parse", "main"), before)
        self.assertEqual(self.git("branch", "--show-current"), "main")

    def test_base_open_nowhere_is_fast_forwarded(self):
        self.git("branch", "-q", "project", "origin/project")
        head = self.advance("project")
        self.check_removed(self.run_wt("project"))
        self.assertEqual(self.git("rev-parse", "project"), head)

    def test_diverged_base_is_left(self):
        self.git("branch", "-q", "project", self.pr_head)
        self.advance("project")
        result = self.run_wt("project")
        self.check_removed(result)
        self.assertIn("could not be fast-forwarded", result.stdout)
        self.assertEqual(self.git("rev-parse", "project"), self.pr_head)

    def test_failed_sync_prints_the_retry(self):
        (self.tmp / "sync-box.sh").write_text("#!/bin/sh\necho 'STOP: no sync'; exit 1\n")
        result = self.run_wt()
        self.assertEqual(result.returncode, 1)
        self.assertFalse(self.wt.exists())
        self.assertIn(f"retry only the sync: {self.tmp}/sync-box.sh {self.repo}\n", result.stdout)

    def test_other_worktrees_stay(self):
        other = self.tmp / "clone-other"
        self.git("worktree", "add", "-q", "-b", "elsewhere", str(other))
        self.check_removed(self.run_wt())
        self.assertTrue((other / ".git").exists())

    def test_known_leftovers_go_and_link_targets_survive(self):
        for path in (".astro/types.d.ts", "public/slug_map.json", "src/__pycache__/a.pyc"):
            self.write(path)
        # pytest ignores its own cache from inside it.
        self.write(".pytest_cache/.gitignore", "*\n")
        self.write(".pytest_cache/v/x")
        for link in ("node_modules", "WRFrontiersDB-Data"):
            (self.wt / link).symlink_to(self.shared)
        self.check_removed(self.run_wt())
        self.assertEqual((self.shared / "keep").read_text(), "shared\n")

    def test_python_packaging_leftovers_go(self):
        for path in (".venv/bin/python", "tools/.venv/pyvenv.cfg", "src/pkg.egg-info/PKG-INFO"):
            self.write(path)
        # Newer Pythons' venv ignores itself from inside, like pytest's cache.
        self.write(".venv/.gitignore", "*\n")
        self.check_removed(self.run_wt())

    def key(self, result):
        return re.search(r"--ignored-ok (\w+)", result.stdout)[1]

    def test_ignored_files_go_once_checked(self):
        for path in ("local.cfg", "personal/notes.md", "personal/caf\u00e9 1.md", "node_modules/a/b"):
            self.write(path, "mine\n")
        (self.wt / "personal/link").symlink_to(self.shared)
        result = self.run_wt()
        self.check_kept(result, "local.cfg (1 file(s)", "CHECK:")
        for entry in ("personal/ (3 file(s)", "node_modules/ (1 file(s)"):
            self.assertIn(entry, result.stdout)
        self.check_kept(self.run_wt(args=("--ignored-ok", "0" * 12)), "local.cfg", "CHECK:")
        self.check_removed(self.run_wt(args=("--ignored-ok", self.key(result))))
        self.assertEqual((self.shared / "keep").read_text(), "shared\n")

    def test_unusual_names(self):
        self.write(".gitignore", "*.cfg\n")
        self.git("commit", "-qam", "ignore", cwd=self.wt)
        self.pr_head = self.git("rev-parse", "wt")
        self.write("caf\u00e9 1.cfg", "1\n")
        first = self.run_wt()
        self.check_kept(first, "(1 file(s)", "CHECK:")
        self.write("caf\u00e9 1.cfg", "22\n")
        self.assertNotEqual(self.key(first), self.key(self.run_wt()))
        self.write('a "b".cfg')
        self.check_kept(self.run_wt(), "cannot check")

    def test_key_does_not_fit_files_changed_since(self):
        self.write("personal/notes.md", "old\n")
        key = self.key(self.run_wt())
        self.write("personal/notes.md", "newer\n")
        self.check_kept(self.run_wt(args=("--ignored-ok", key)), "personal/", "CHECK:")
        self.write("personal/more.md")
        self.check_kept(self.run_wt(args=("--ignored-ok", key)), "personal/", "CHECK:")

    def test_key_does_not_cover_work(self):
        self.write("local.cfg")
        key = self.key(self.run_wt())
        self.write("new")
        self.check_kept(self.run_wt(args=("--ignored-ok", key)), "?? new")

    def test_packaging_names_that_are_not_ignored_directories_are_checked(self):
        self.write("pkg.egg-info", "mine\n")
        self.check_kept(self.run_wt(), "  pkg.egg-info (", "CHECK:")
        (self.wt / "pkg.egg-info").unlink()
        (self.wt / ".venv").symlink_to(self.shared)
        self.check_kept(self.run_wt(), "  .venv (", "CHECK:")
        (self.wt / ".venv").unlink()
        self.write(".gitignore", "")
        self.git("commit", "-qam", "ignore nothing", cwd=self.wt)
        self.pr_head = self.git("rev-parse", "wt")
        for path in (".venv/x", "pkg.egg-info/PKG-INFO"):
            with self.subTest(path=path):
                self.write(path)
                self.check_kept(self.run_wt(), f"?? {path}")

    def test_files_that_would_be_lost_stop(self):
        for path in ("tracked", "new"):
            with self.subTest(path=path):
                self.write(path, "mine\n")
                self.check_kept(self.run_wt(), path.split("/")[0])
                self.assertEqual((self.wt / path).read_text(), "mine\n")
                self.git("checkout", "-q", ".", cwd=self.wt)
                self.git("clean", "-qfdx", cwd=self.wt)

    def test_staged_file_stops(self):
        self.write("staged")
        self.git("add", "staged", cwd=self.wt)
        self.check_kept(self.run_wt(), "staged")

    def test_unknown_link_stops(self):
        (self.wt / "mine").symlink_to(self.shared)
        self.check_kept(self.run_wt(), "mine")

    def test_commit_after_the_pr_stops(self):
        self.git("commit", "-q", "--allow-empty", "-m", "later", cwd=self.wt)
        self.check_kept(self.run_wt(), "not in the merged PR")

    def test_behind_the_pr_is_fine(self):
        self.git("reset", "-q", "--hard", "HEAD~1", cwd=self.wt)
        self.check_removed(self.run_wt())

    def test_nested_checkout_stops(self):
        for path in ("WRFrontiersDB-Data", ".astro/deep", ".venv/src/dep"):
            with self.subTest(path=path):
                nested = self.wt / path
                self.git("worktree", "add", "-q", "--detach", str(nested))
                self.check_kept(self.run_wt(), f"nested checkout: {path}")
                self.git("worktree", "remove", "--force", str(nested))

    def test_locked_worktree_stops(self):
        self.git("worktree", "lock", str(self.wt))
        self.check_kept(self.run_wt(), "could not remove")

    def test_unmerged_stops(self):
        self.check_kept(self.run_wt(state="OPEN"), "need MERGED")

    def add_submodule(self):
        self.git("-c", "protocol.file.allow=always", "submodule", "--quiet", "add",
                 str(self.tmp / "origin.git"), "vendor/design", cwd=self.wt)
        self.git("commit", "-qm", "submodule", cwd=self.wt)
        self.pr_head = self.git("rev-parse", "wt")
        return self.wt / "vendor/design"

    def test_clean_submodule_goes(self):
        self.add_submodule()
        self.check_removed(self.run_wt())

    def test_submodule_work_stops(self):
        sub = self.add_submodule()
        self.git("switch", "-qc", "mine", cwd=sub)
        self.git("commit", "-q", "--allow-empty", "-m", "mine", cwd=sub)
        self.git("switch", "-q", "main", cwd=sub)
        self.check_kept(self.run_wt(), "on no remote")
        self.git("branch", "-qD", "mine", cwd=sub)
        exclude = self.git("rev-parse", "--path-format=absolute", "--git-path",
                           "info/exclude", cwd=sub)
        Path(exclude).parent.mkdir(exist_ok=True)
        Path(exclude).write_text("ignored\n")
        self.write("vendor/design/ignored")
        self.check_kept(self.run_wt(), "in submodule vendor/design: ignored (1 file(s)", "CHECK:")

    def test_failing_status_stops(self):
        """A submodule replaced by a link: git status errors, with no output."""
        sub = self.add_submodule()
        shutil.rmtree(sub)
        sub.symlink_to(self.shared)
        self.check_kept(self.run_wt(), "git status failed")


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
        return subprocess.run([str(SKILL / "sync-box.sh"), "--list-submodules", *args],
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


if __name__ == "__main__":
    unittest.main()
