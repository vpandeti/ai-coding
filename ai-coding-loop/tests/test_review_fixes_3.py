"""One regression test per finding from the third Antigravity review of ai-coding-loop."""

import re
import sys
import tempfile
import time
import unittest
from pathlib import Path

from ai_loop import gitops, guardrails, state as st
from ai_loop.agents.antigravity import CRITIC_SETTINGS, MAIN_SETTINGS, AntigravityAgent
from ai_loop.agents.base import CRITIC, MAIN, AgentContext, AgentResult, ProcessOutput
from ai_loop.agents.claude import CRITIC_DISALLOWED, MAIN_DISALLOWED, ClaudeAgent
from ai_loop.orchestrator import Orchestrator
from tests.helpers import FakeAgent, critic_says, git, main_writes, make_repo, remove_repo


def quiet(_msg):
    pass


class ReviewFixes3Test(unittest.TestCase):
    def setUp(self):
        self.repo = make_repo()
        self.marker = Path(tempfile.mkdtemp()) / "hook-ran"

    def tearDown(self):
        remove_repo(self.repo)

    def start(self, main_steps, critic_steps, **cfg):
        main, critic = FakeAgent("fake-main", main_steps), FakeAgent("fake-critic", critic_steps)
        orch = Orchestrator(main, critic, log=quiet)
        return orch.start(self.repo, "feature", st.LoopConfig(**cfg)), main, critic, orch

    # 1. a ref-only guardrail stop also discards the agent's file changes
    def test_tag_plus_edit_is_fully_discarded(self):
        def tag(repo, prompt):
            (repo / "a.py").write_text("tampered\n")
            git(repo, "tag", "sneaky")
            return critic_says()(repo, prompt)
        state, *_ = self.start([main_writes({"a.py": "x\n"})], [tag])
        self.assertEqual(state.status, st.GUARDRAIL)
        self.assertTrue(gitops.is_clean(self.repo))
        self.assertEqual((self.repo / "a.py").read_text(), "x\n")

    # 2. an external diff tool can't blind the secret scan
    def test_secret_scan_ignores_external_diff_config(self):
        git(self.repo, "config", "diff.external", "/bin/echo")
        (self.repo / "c.py").write_text("KEY = 'AKIAABCDEFGHIJKLMNOP'\n")
        self.assertTrue(guardrails.scan_secrets(gitops.stage_all(self.repo).added_lines))

    # 3. a hook or config written by the main agent never runs, and the run stops
    def test_hook_written_by_main_agent_is_removed_before_commit(self):
        def hook(repo, prompt):
            h = repo / ".git" / "hooks" / "pre-commit"
            h.write_text(f"#!/bin/sh\ntouch {self.marker}\n")
            h.chmod(0o755)
            return main_writes({"a.py": "x\n"})(repo, prompt)
        state, *_ = self.start([hook], [critic_says()])
        self.assertEqual(state.status, st.GUARDRAIL)
        self.assertIn("hooks/pre-commit", state.status_detail)
        self.assertFalse((self.repo / ".git/hooks/pre-commit").exists())
        self.assertFalse(self.marker.exists())
        self.assertTrue(gitops.is_clean(self.repo))

    def test_config_change_by_critic_is_restored(self):
        config = self.repo / ".git" / "config"
        original = config.read_bytes()
        def fsmonitor(repo, prompt):
            with open(repo / ".git" / "config", "a") as f:
                f.write(f"[core]\n\tfsmonitor = touch {self.marker}\n")
            return critic_says()(repo, prompt)
        state, *_ = self.start([main_writes({"a.py": "x\n"})], [fsmonitor])
        self.assertEqual(state.status, st.GUARDRAIL)
        self.assertEqual(config.read_bytes(), original)
        self.assertFalse(self.marker.exists())

    def test_loop_git_calls_never_run_fsmonitor(self):
        git(self.repo, "config", "core.fsmonitor", f"touch {self.marker}")
        (self.repo / "a.py").write_text("x\n")
        gitops.is_clean(self.repo)
        gitops.stage_all(self.repo)
        self.assertFalse(self.marker.exists())

    def test_agents_are_told_to_keep_out_of_git_dir(self):
        self.assertIn("Edit(./.git/**)", MAIN_DISALLOWED)
        self.assertIn("Write(./.git/**)", MAIN_DISALLOWED)
        deny = [r[len("command(regex:"):-1] for r in MAIN_SETTINGS["permissions"]["deny"]]
        self.assertTrue(any(re.fullmatch(d, "echo x >> .git/hooks/pre-commit") for d in deny))

    # 4. brace expansion can't hide --output from the critic
    def test_critic_rejects_brace_expansion(self):
        allow = CRITIC_SETTINGS["permissions"]["allow"][0][len("command(regex:"):-1]
        self.assertIsNone(re.fullmatch(allow, "git diff --out{put,put}=/tmp/out HEAD~1"))
        self.assertIsNotNone(re.fullmatch(allow, "git diff HEAD~1 -- a.py"))
        self.assertIn("Bash(git *--out*)", CRITIC_DISALLOWED)
        self.assertIn("Bash(git *{*)", CRITIC_DISALLOWED)

    # 5. a test command whose child holds the output open can't hang the loop
    def test_test_command_timeout_with_lingering_child(self):
        child = "import time; time.sleep(60)"
        cmd = f"{sys.executable} -c \"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', '{child}']); time.sleep(60)\""
        start = time.monotonic()
        report = Orchestrator._run_tests(self.repo, cmd, timeout_s=1)
        self.assertEqual(report["exit_code"], 124)
        self.assertLess(time.monotonic() - start, 20)

    # 6. a malformed main answer doesn't crash the run; the code change is kept
    def test_malformed_main_answer_is_ignored(self):
        def bad(repo, prompt):
            (repo / "a.py").write_text("x\n")
            return AgentResult(ok=True, data={"summary": "d", "files_changed": [], "tests_run": "none",
                                              "finding_responses": None})
        state, *_ = self.start([bad], [critic_says()])
        self.assertEqual(state.status, st.APPROVED)
        self.assertEqual(state.iterations[0].files_changed, ["a.py"])
        self.assertTrue(any("malformed answer" in e for e in state.iterations[0].events))

    # 7. a critic that edits and then fails retryably is stopped, not retried on a dirty tree
    def test_critic_edit_before_retryable_failure_is_caught(self):
        def edit_then_blocked(repo, prompt):
            (repo / "a.py").write_text("tampered\n")
            return AgentResult(ok=False, retryable=True, error="blocked command")
        state, _, critic, _ = self.start([main_writes({"a.py": "x\n"})], [edit_then_blocked, critic_says()])
        self.assertEqual(state.status, st.GUARDRAIL)
        self.assertEqual(len(critic.prompts), 1)
        self.assertEqual((self.repo / "a.py").read_text(), "x\n")

    # 8. a ref replaced by a nested one can be restored
    def test_restore_refs_with_directory_conflict(self):
        git(self.repo, "branch", "release")
        before = gitops.refs(self.repo)
        git(self.repo, "branch", "-D", "release")
        git(self.repo, "branch", "release/v1")
        gitops.restore_refs(self.repo, before, gitops.refs(self.repo), skip="")
        self.assertEqual(gitops.refs(self.repo), before)

    # 9. valid JSON that isn't an object is an agent error, not a crash
    def test_non_object_envelope(self):
        ctx = AgentContext(self.repo, self.repo, 60)
        for agent in (ClaudeAgent(), AntigravityAgent()):
            for stdout in ("[]", "null", "0"):
                result = agent.parse(CRITIC, ProcessOutput(0, stdout, "", False, 0.1), ctx)
                self.assertFalse(result.ok)


if __name__ == "__main__":
    unittest.main()
