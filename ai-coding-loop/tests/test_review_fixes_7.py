"""Regression tests for the seventh Antigravity review of ai-coding-loop."""

import io
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

from ai_loop import cli, gitops, state as st
from ai_loop.agents.antigravity import MAIN_SETTINGS
from ai_loop.agents.claude import MAIN_DISALLOWED
from ai_loop.orchestrator import Orchestrator
from tests.helpers import FakeAgent, critic_says, git, main_writes, make_repo, remove_repo


def quiet(_msg):
    pass


class ReviewFixes7Test(unittest.TestCase):
    def setUp(self):
        self.repo = make_repo()
        self.outside = Path(tempfile.mkdtemp())
        self.marker = self.outside / "ran"

    def tearDown(self):
        hooks = self.repo / ".git" / "hooks"
        if hooks.is_dir() and not hooks.is_symlink():
            os.chmod(hooks, 0o755)
        remove_repo(self.repo)
        shutil.rmtree(self.outside, ignore_errors=True)

    def start(self, main_steps, critic_steps, **cfg):
        main, critic = FakeAgent("fake-main", main_steps), FakeAgent("fake-critic", critic_steps)
        return Orchestrator(main, critic, log=quiet).start(self.repo, "feature", st.LoopConfig(**cfg))

    # 1. a .git swapped for a symlink is never restored into, and git isn't run again
    def test_dotgit_swapped_for_symlink(self):
        victim = self.outside / "ssh"
        victim.mkdir()
        (victim / "config").write_text("Host x\n")

        def swap(repo, prompt):
            os.rename(repo / ".git", repo / ".git-orig")
            os.symlink(victim, repo / ".git")
            return main_writes({"a.py": "x\n"})(repo, prompt)
        state = self.start([swap], [critic_says()])
        self.assertEqual(state.status, st.GUARDRAIL)
        self.assertIn("replaced", state.status_detail)
        self.assertEqual((victim / "config").read_text(), "Host x\n")
        self.assertEqual(sorted(os.listdir(victim)), ["config"])
        os.unlink(self.repo / ".git")
        os.rename(self.repo / ".git-orig", self.repo / ".git")

    # 2. an unreadable hooks folder can't hide a planted hook
    def test_unreadable_hooks_folder_stops_the_run(self):
        for empty in (False, True):
            with self.subTest(empty_hooks=empty):
                remove_repo(self.repo)
                self.repo = make_repo()
                if empty:
                    for f in (self.repo / ".git" / "hooks").iterdir():
                        f.unlink()

                def hide(repo, prompt):
                    hook = repo / ".git" / "hooks" / "pre-commit"
                    hook.write_text(f"#!/bin/sh\ntouch {self.marker}\n")
                    hook.chmod(0o755)
                    os.chmod(repo / ".git" / "hooks", 0o311)
                    return main_writes({"a.py": "x\n"})(repo, prompt)
                state = self.start([hide], [critic_says()])
                self.assertEqual(state.status, st.GUARDRAIL)
                self.assertIn("Do not run git", state.status_detail)
                self.assertFalse(self.marker.exists())
                os.chmod(self.repo / ".git" / "hooks", 0o755)

    # 3. a colon in a file name doesn't break staging
    def test_colon_in_file_name(self):
        (self.repo / "12:00.json").write_text("{}\n")
        (self.repo / "a:x 160000 y").write_text("x\n")
        change = gitops.stage_all(self.repo)
        self.assertEqual(sorted(change.files), ["12:00.json", "a:x 160000 y"])
        self.assertEqual(change.gitlinks, [])

    # 4. index flags can't hide edits to tracked files
    def test_skip_worktree_edit_is_caught_and_undone(self):
        (self.repo / ".github").mkdir()
        (self.repo / ".github" / "ci.yml").write_text("a\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "ci")

        def skip(repo, prompt):
            git(repo, "update-index", "--skip-worktree", ".github/ci.yml")
            (repo / ".github" / "ci.yml").write_text("tampered\n")
            return main_writes({"a.py": "x\n"})(repo, prompt)
        state = self.start([skip], [critic_says()])
        self.assertEqual(state.status, st.GUARDRAIL)
        self.assertIn("ignore edits", state.status_detail)
        self.assertEqual((self.repo / ".github" / "ci.yml").read_text(), "a\n")
        self.assertEqual(gitops.index_flags(self.repo), {})

    def test_assume_unchanged_is_caught(self):
        def assume(repo, prompt):
            git(repo, "update-index", "--assume-unchanged", "README.md")
            (repo / "README.md").write_text("tampered\n")
            return main_writes({"a.py": "x\n"})(repo, prompt)
        state = self.start([assume], [critic_says()])
        self.assertEqual(state.status, st.GUARDRAIL)
        self.assertEqual((self.repo / "README.md").read_text(), "# demo\n")

    def test_update_index_is_denied(self):
        import re
        self.assertIn("Bash(git update-index:*)", MAIN_DISALLOWED)
        deny = [r[len("command(regex:"):-1] for r in MAIN_SETTINGS["permissions"]["deny"]]
        self.assertTrue(any(re.fullmatch(d, "git update-index --skip-worktree a") for d in deny))

    # 5. the loop never runs hooks, and an in-repo hooks folder is protected
    def test_loop_never_runs_hooks(self):
        hooks = self.repo / ".husky"
        hooks.mkdir()
        (hooks / "pre-commit").write_text(f"#!/bin/sh\ntouch {self.marker}\n")
        (hooks / "pre-commit").chmod(0o755)
        git(self.repo, "add", ".")
        git(self.repo, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "husky")
        git(self.repo, "config", "core.hooksPath", ".husky")
        state = self.start([main_writes({"a.py": "x\n"})], [critic_says()])
        self.assertEqual(state.status, st.APPROVED)
        self.assertFalse(self.marker.exists())
        self.assertIn(".husky/**", state.config.protected)

    def test_agent_editing_in_repo_hooks_folder_is_stopped(self):
        (self.repo / ".husky").mkdir()
        git(self.repo, "config", "core.hooksPath", ".husky")

        def edit_hook(repo, prompt):
            return main_writes({".husky/pre-commit": "#!/bin/sh\necho hi\n", "a.py": "x\n"})(repo, prompt)
        state = self.start([edit_hook], [critic_says()])
        self.assertEqual(state.status, st.GUARDRAIL)
        self.assertFalse((self.repo / ".husky" / "pre-commit").exists())

    # 6. an empty --task-file is a usage error, not a crash
    def test_empty_task_file(self):
        with redirect_stderr(io.StringIO()):
            code = cli.main(["run", "--repo", str(self.repo), "--main", "claude", "--critic", "codex", "--task-file", ""])
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
