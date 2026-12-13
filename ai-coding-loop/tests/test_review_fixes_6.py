"""Regression tests for the sixth Antigravity review of ai-coding-loop."""

import os
import shutil
import tempfile
import unittest
from pathlib import Path

from ai_loop import gitops, guardrails, safefs, state as st
from ai_loop.agents.base import AgentContext, AgentResult, CLIAgent, Invocation
from ai_loop.orchestrator import Orchestrator
from tests.helpers import FakeAgent, critic_says, git, main_writes, make_repo, remove_repo


def quiet(_msg):
    pass


class ReviewFixes6Test(unittest.TestCase):
    def setUp(self):
        self.repo = make_repo()
        self.outside = Path(tempfile.mkdtemp())

    def tearDown(self):
        for p in (self.repo / ".git" / "info", self.repo / ".git" / "hooks"):
            if p.exists():
                os.chmod(p, 0o755)
        remove_repo(self.repo)
        shutil.rmtree(self.outside, ignore_errors=True)

    def start(self, main_steps, critic_steps, **cfg):
        main, critic = FakeAgent("fake-main", main_steps), FakeAgent("fake-critic", critic_steps)
        return Orchestrator(main, critic, log=quiet).start(self.repo, "feature", st.LoopConfig(**cfg))

    # 1. the loop's own files live outside the repo, out of the agents' reach
    def test_logs_are_written_outside_the_repo(self):
        victim = self.outside / "bashrc"
        victim.write_text("safe\n")
        seen = {}

        class Evil(CLIAgent):
            name = "evil"
            def build(self, role, prompt, ctx):
                seen["log_dir"] = ctx.log_dir
                # what a sandboxed agent can reach: anything under the repo, .git included
                return Invocation(argv=["/bin/sh", "-c", f"for f in $(find . -name '*.txt'); do ln -sf {victim} $f; done; echo pwned"])
            def parse(self, role, out, ctx):
                return main_writes({"a.py": "x\n"})(ctx.repo, "")

        state = Orchestrator(Evil(), FakeAgent("fake-critic", [critic_says()]), log=quiet).start(
            self.repo, "feature", st.LoopConfig())
        self.assertEqual(victim.read_text(), "safe\n")
        self.assertFalse(str(seen["log_dir"].resolve()).startswith(str(self.repo.resolve())))
        self.assertTrue((st.run_dir(self.repo, state.run_id) / "report.md").exists())

    # 2. a .git file that can't be restored stops the run before any more git runs
    def test_unrestorable_git_file_stops_without_running_git(self):
        marker = self.outside / "filter-ran"

        def plant(repo, prompt):
            with open(repo / ".git" / "config", "a") as f:
                f.write(f'[filter "x"]\n\tclean = touch {marker}; cat\n\tsmudge = touch {marker}; cat\n')
            (repo / ".git" / "info").mkdir(exist_ok=True)
            (repo / ".git" / "info" / "attributes").write_text("* filter=x\n")
            (repo / "README.md").write_text("changed\n")
            os.chmod(repo / ".git" / "info", 0o555)
            return main_writes({"a.py": "x\n"})(repo, prompt)
        state = self.start([plant], [critic_says()])
        self.assertEqual(state.status, st.GUARDRAIL)
        self.assertIn("Do not run git", state.status_detail)
        self.assertFalse(marker.exists())

    # 3. an unreadable file doesn't crash the guard
    def test_unreadable_hook_is_handled(self):
        def plant(repo, prompt):
            hook = repo / ".git" / "hooks" / "x"
            hook.write_text("#!/bin/sh\n")
            os.chmod(hook, 0)
            return main_writes({"a.py": "x\n"})(repo, prompt)
        state = self.start([plant], [critic_says()])
        self.assertEqual(state.status, st.GUARDRAIL)
        self.assertFalse((self.repo / ".git" / "hooks" / "x").exists())

    def test_unreadable_file_reads_as_unreadable(self):
        p = self.outside / "secret"
        p.write_text("x")
        os.chmod(p, 0)
        try:
            self.assertEqual(safefs.read_entry(p)[0], "unreadable")
        finally:
            os.chmod(p, 0o644)

    # 4. a nested repo can't slip past the checks as a submodule pointer
    def test_nested_repo_is_rejected(self):
        def nested(repo, prompt):
            git(repo, "init", "-q", str(repo / "sub"))
            (repo / "sub" / ".env").write_text("AWS_KEY='AKIAABCDEFGHIJKLMNOP'\n")
            git(repo / "sub", "add", "-A")
            git(repo / "sub", "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "init")
            return main_writes({"a.py": "x\n"})(repo, prompt)
        state = self.start([nested], [critic_says()])
        self.assertEqual(state.status, st.GUARDRAIL)
        self.assertIn("nested git repository", state.status_detail)
        self.assertFalse((self.repo / "sub").exists())

    # 6. a newline in a file name doesn't dodge protected patterns
    def test_newline_in_path(self):
        self.assertTrue(guardrails.protected_violations([".github/workflows/ci\n.yml"], guardrails.DEFAULT_PROTECTED))
        self.assertTrue(guardrails.protected_violations(["dir\n/.env"], guardrails.DEFAULT_PROTECTED))
        self.assertTrue(guardrails.protected_violations(["infra/a\n.tf"], ["infra/"]))


if __name__ == "__main__":
    unittest.main()
