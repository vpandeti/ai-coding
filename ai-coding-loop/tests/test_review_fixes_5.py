"""Regression tests for the fifth Antigravity review of ai-coding-loop."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from ai_loop import gitops, guardrails, state as st
from ai_loop.orchestrator import LoopError, Orchestrator
from tests.helpers import FakeAgent, critic_says, git, main_writes, make_repo, remove_repo


def quiet(_msg):
    pass


class ReviewFixes5Test(unittest.TestCase):
    def setUp(self):
        self.repo = make_repo()
        self.outside = Path(tempfile.mkdtemp())  # stands for anywhere outside the repo

    def tearDown(self):
        remove_repo(self.repo)
        shutil.rmtree(self.outside, ignore_errors=True)

    def start(self, main_steps, critic_steps, **cfg):
        main, critic = FakeAgent("fake-main", main_steps), FakeAgent("fake-critic", critic_steps)
        return Orchestrator(main, critic, log=quiet).start(self.repo, "feature", st.LoopConfig(**cfg))

    def ignore(self, pattern):
        (self.repo / ".gitignore").write_text(pattern + "\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "ignore")

    # 1. restoring a gitignored protected file never writes through a symlink
    def test_env_replaced_by_symlink_does_not_overwrite_its_target(self):
        self.ignore(".env")
        (self.repo / ".env").write_text("SECRET=1\n")
        victim = self.outside / "victim.txt"
        victim.write_text("precious\n")

        def link(repo, prompt):
            (repo / ".env").unlink()
            os.symlink(victim, repo / ".env")
            return main_writes({"a.py": "x\n"})(repo, prompt)
        state = self.start([link], [critic_says()])
        self.assertEqual(state.status, st.GUARDRAIL)
        self.assertEqual(victim.read_text(), "precious\n")
        self.assertFalse((self.repo / ".env").is_symlink())
        self.assertEqual((self.repo / ".env").read_text(), "SECRET=1\n")

    def test_parent_folder_replaced_by_symlink_is_not_written_through(self):
        self.ignore(".env")
        (self.repo / "config").mkdir()
        (self.repo / "config" / ".env").write_text("SECRET=1\n")

        def swap(repo, prompt):
            shutil.rmtree(repo / "config")
            os.symlink(self.outside, repo / "config")
            return main_writes({"a.py": "x\n"})(repo, prompt)
        state = self.start([swap], [critic_says()])
        self.assertEqual(state.status, st.GUARDRAIL)
        self.assertFalse((self.outside / ".env").exists())
        saved = [e for e in state.iterations[0].events if "saved in" in e]
        self.assertTrue(saved)
        folder = Path(saved[0].rsplit("saved in ", 1)[1])
        self.assertEqual((folder / "config" / ".env").read_text(), "SECRET=1\n")
        shutil.rmtree(folder)

    def test_deleted_parent_folder_is_recreated(self):
        self.ignore(".env")
        (self.repo / "config").mkdir()
        (self.repo / "config" / ".env").write_text("SECRET=1\n")

        def delete(repo, prompt):
            shutil.rmtree(repo / "config")
            return main_writes({"a.py": "x\n"})(repo, prompt)
        state = self.start([delete], [critic_says()])
        self.assertEqual(state.status, st.GUARDRAIL)
        self.assertEqual((self.repo / "config" / ".env").read_text(), "SECRET=1\n")
        self.assertTrue(gitops.is_clean(self.repo))

    def test_new_gitignored_symlink_is_caught(self):
        self.ignore(".env")
        target = self.outside / "keys"
        target.write_text("k\n")

        def link(repo, prompt):
            os.symlink(target, repo / ".env")
            return main_writes({"a.py": "x\n"})(repo, prompt)
        state = self.start([link], [critic_says()])
        self.assertEqual(state.status, st.GUARDRAIL)
        self.assertFalse(os.path.lexists(self.repo / ".env"))
        self.assertEqual(target.read_text(), "k\n")

    def test_symlinked_hooks_folder_does_not_delete_outside_files(self):
        keep = self.outside / "important.txt"
        keep.write_text("keep me\n")

        def swap_hooks(repo, prompt):
            shutil.rmtree(repo / ".git" / "hooks")
            os.symlink(self.outside, repo / ".git" / "hooks")
            return main_writes({"a.py": "x\n"})(repo, prompt)
        state = self.start([swap_hooks], [critic_says()])
        self.assertEqual(state.status, st.GUARDRAIL)
        self.assertEqual(keep.read_text(), "keep me\n")
        self.assertFalse((self.repo / ".git" / "hooks").is_symlink())

    # 2. Ctrl-C after a branch switch leaves that branch alone
    def test_interrupt_after_branch_switch_keeps_the_other_branch(self):
        def switch_then_interrupt(repo, prompt):
            git(repo, "switch", "-q", "main")
            (repo / "wip.py").write_text("x\n")
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.start([switch_then_interrupt], [])
        self.assertTrue((self.repo / "wip.py").exists())

    # 3. files git calls binary are still counted and scanned
    def test_files_marked_binary_are_scanned(self):
        (self.repo / ".gitattributes").write_text("*.py -diff\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "attributes")
        (self.repo / "config.py").write_text('AWS_KEY = "AKIAABCDEFGHIJKLMNOP"\n' * 3)
        change = gitops.stage_all(self.repo)
        self.assertEqual(change.lines_added, 3)
        self.assertTrue(guardrails.scan_secrets(change.added_lines))

    def test_file_with_nul_byte_is_scanned(self):
        (self.repo / "config.py").write_bytes(b'\x00\nAWS_KEY = "AKIAABCDEFGHIJKLMNOP"\n')
        change = gitops.stage_all(self.repo)
        self.assertEqual(change.lines_added, 2)
        self.assertTrue(guardrails.scan_secrets(change.added_lines))

    def test_gitattributes_is_protected(self):
        self.assertTrue(guardrails.protected_violations([".gitattributes"], guardrails.DEFAULT_PROTECTED))

    # 5. a repo with no commits is refused before any branch is created
    def test_repo_without_commits_is_refused(self):
        empty = self.outside / "empty"
        subprocess.run(["git", "init", "-q", "-b", "main", str(empty)], check=True)
        with self.assertRaises(LoopError):
            Orchestrator(FakeAgent("m", []), FakeAgent("c", []), log=quiet).start(empty, "f", st.LoopConfig())
        self.assertEqual(gitops.current_branch(empty), "main")


if __name__ == "__main__":
    unittest.main()
