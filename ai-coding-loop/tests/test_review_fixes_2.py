"""One regression test per finding from the second Antigravity review of ai-coding-loop."""

import io
import json
import os
import re
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from ai_loop import cli, gitops, guardrails, state as st
from ai_loop.agents.antigravity import CRITIC_SETTINGS, AntigravityAgent
from ai_loop.agents.base import CRITIC, AgentContext, AgentResult, run_process
from ai_loop.agents.claude import ClaudeAgent
from ai_loop.orchestrator import Orchestrator
from tests.helpers import FakeAgent, critic_says, finding, git, main_writes, make_repo, remove_repo


def quiet(_msg):
    pass


def blocked(repo, prompt):
    return AgentResult(ok=False, retryable=True, error="stopped after a blocked command")


class ReviewFixes2Test(unittest.TestCase):
    def setUp(self):
        self.repo = make_repo()

    def tearDown(self):
        remove_repo(self.repo)

    def start(self, main_steps, critic_steps, **cfg):
        main, critic = FakeAgent("fake-main", main_steps), FakeAgent("fake-critic", critic_steps)
        orch = Orchestrator(main, critic, log=quiet)
        return orch.start(self.repo, "feature", st.LoopConfig(**cfg)), main, critic, orch

    # 1. no discard-and-retry after the agent switched branches
    def test_retry_does_not_reset_a_branch_the_agent_switched_to(self):
        def switch_then_blocked(repo, prompt):
            git(repo, "switch", "-q", "main")
            (repo / "wip.py").write_text("x\n")
            return blocked(repo, prompt)
        state, main, *_ = self.start([switch_then_blocked, main_writes({"a.py": "x\n"})], [])
        self.assertEqual(state.status, st.GUARDRAIL)
        self.assertTrue((self.repo / "wip.py").exists())  # nothing was reset on main
        self.assertEqual(len(main.prompts), 1)  # and there was no retry

    # 2. a critic answer that doesn't match the schema never approves
    def test_malformed_critic_answer_is_an_agent_error(self):
        def stray_json(repo, prompt):
            return AgentResult(ok=True, data={"role": "admin"}, text='Critical: `{"role": "admin"}` is trusted')
        state, _, critic, _ = self.start([main_writes({"a.py": "x\n"})], [stray_json, stray_json])
        self.assertEqual(state.status, st.AGENT_ERROR)
        self.assertIn("verdict is missing", state.status_detail)
        self.assertEqual(len(critic.prompts), 2)  # retried once

    # 3. an added line starting with '++ ' is still scanned, and nothing leaks into a file name
    def test_added_line_that_looks_like_a_header(self):
        secret = "AKIAABCDEFGHIJKLMNOP"
        (self.repo / "a.txt").write_text(f'x = 1\n++ token = "{secret}"\n')
        change = gitops.stage_all(self.repo)
        self.assertEqual({f for f, _ in change.added_lines}, {"a.txt"})
        hits = guardrails.scan_secrets(change.added_lines)
        self.assertEqual(len(hits), 1)
        self.assertNotIn(secret, hits[0])

    # 4. quoting can't hide --output from the critic, and both critics are sandboxed
    def test_critic_allowlist_rejects_quotes_and_backslashes(self):
        allow = CRITIC_SETTINGS["permissions"]["allow"][0][len("command(regex:"):-1]
        for cmd in ("git diff --'output'=/tmp/x", 'git diff --"output"=/tmp/x', "git show --out\\put=/tmp/x"):
            self.assertIsNone(re.fullmatch(allow, cmd), cmd)
        self.assertIsNotNone(re.fullmatch(allow, "git diff HEAD~1 -- a.py && grep -rn token src"))

    def test_critics_run_sandboxed(self):
        ctx = AgentContext(Path("."), Path("/tmp/x"), 60)
        self.assertIn("--sandbox", AntigravityAgent().build(CRITIC, "p", ctx).argv)
        argv = ClaudeAgent().build(CRITIC, "p", ctx).argv
        settings = json.loads(argv[argv.index("--settings") + 1])
        self.assertTrue(settings["sandbox"]["enabled"])
        self.assertFalse(settings["sandbox"]["allowUnsandboxedCommands"])
        self.assertFalse(settings["sandbox"]["autoAllowBashIfSandboxed"])  # the allowlist still applies

    # 5. other refs moved by the agent are noticed and restored
    def test_main_agent_moving_other_refs_is_undone(self):
        def move_refs(repo, prompt):
            sneaky = git(repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "sneaky").strip()
            git(repo, "-C", ".", "branch", "-f", "main", sneaky)
            git(repo, "update-ref", "refs/tags/sneaky", sneaky)
            (repo / "a.py").write_text("x\n")
            return main_writes({"a.py": "x\n"})(repo, prompt)
        base = gitops.head(self.repo)
        state, *_ = self.start([move_refs], [])
        self.assertEqual(state.status, st.GUARDRAIL)
        self.assertIn("refs/heads/main", state.status_detail)
        self.assertEqual(git(self.repo, "rev-parse", "main").strip(), base)
        self.assertNotIn("refs/tags/sneaky", gitops.refs(self.repo))

    def test_critic_creating_a_tag_is_undone(self):
        def tag(repo, prompt):
            git(repo, "tag", "approved-by-me")
            return critic_says()(repo, prompt)
        state, *_ = self.start([main_writes({"a.py": "x\n"})], [tag])
        self.assertEqual(state.status, st.GUARDRAIL)
        self.assertNotIn("refs/tags/approved-by-me", gitops.refs(self.repo))

    # 6. resume re-reviews after a critic guardrail stop, and at the hard limit
    def test_resume_after_critic_guardrail_reviews_the_existing_commit(self):
        def tamper(repo, prompt):
            (repo / "a.py").write_text("tampered\n")
            return critic_says()(repo, prompt)
        state, main, critic, orch = self.start([main_writes({"a.py": "x\n"})], [tamper])
        self.assertEqual(state.status, st.GUARDRAIL)
        critic.steps = [critic_says(finding("minor"))]
        resumed = orch.resume(st.load(self.repo, state.run_id), rounds=1)
        self.assertEqual(resumed.status, st.APPROVED)
        self.assertEqual(len(main.prompts), 1)

    def test_pending_review_can_be_resumed_at_the_hard_limit(self):
        def fails(repo, prompt):
            return AgentResult(ok=False, error="network down")
        state, main, critic, orch = self.start([main_writes({"a.py": "x\n"})], [fails], max_iterations=1)
        self.assertEqual(state.status, st.AGENT_ERROR)
        critic.steps = [critic_says(finding("critical"))]
        with mock.patch.object(guardrails, "HARD_MAX_ITERATIONS", 1):
            resumed = orch.resume(st.load(self.repo, state.run_id), rounds=1)
        self.assertTrue(resumed.iterations[0].critic_ok)
        self.assertEqual(len(resumed.iterations), 1)
        self.assertEqual(resumed.status, st.MAX_ITERATIONS)

    # 7. non-UTF-8 agent output doesn't crash the run
    def test_non_utf8_agent_output(self):
        out = run_process([sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'caf\\xe9')"],
                          cwd=Path("."), stdin=None, timeout_s=30)
        self.assertEqual(out.returncode, 0)
        self.assertTrue(out.stdout.startswith("caf"))

    # 8. a child that ignores SIGTERM can't hang a timeout
    def test_timeout_kills_children_that_ignore_sigterm(self):
        grandchild = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
        parent = (f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {grandchild!r}]); "
                  "time.sleep(60)")
        start = time.monotonic()
        out = run_process([sys.executable, "-c", parent], cwd=Path("."), stdin=None, timeout_s=1)
        self.assertTrue(out.timed_out)
        self.assertLess(time.monotonic() - start, 20)

    # 9. anchored folder globs stay anchored
    def test_anchored_globs(self):
        self.assertFalse(guardrails.protected_violations(["tests/config/test_loader.py"], ["config/**"]))
        self.assertTrue(guardrails.protected_violations(["config/app.yml"], ["config/**"]))
        self.assertFalse(guardrails.protected_violations(["docs/.github/x.md"], [".github/**"]))
        self.assertTrue(guardrails.protected_violations(["a/infra/main.tf"], ["infra/"]))

    # 10. --dry-run shows the commands with the real settings
    def test_dry_run_uses_the_given_settings(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(["run", "--repo", str(self.repo), "--main", "antigravity", "--critic", "claude",
                             "--task", "t", "--timeout", "300", "--main-model", "gemini-x",
                             "--critic-model", "opus-x", "--max-budget-usd", "2", "--dry-run"])
        text = buf.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("--print-timeout 300s", text)
        self.assertIn("--model gemini-x", text)
        self.assertIn("--model opus-x", text)
        self.assertIn("--max-budget-usd 2", text)


if __name__ == "__main__":
    unittest.main()
