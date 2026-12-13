"""One regression test per finding from the Antigravity review of ai-coding-loop."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ai_loop import cli, gitops, guardrails, state as st
from ai_loop.agents.base import AgentContext, AgentResult, run_process
from ai_loop.agents.codex import CodexAgent
from ai_loop.orchestrator import LoopError, Orchestrator
from tests.helpers import FakeAgent, critic_says, finding, git, main_writes, make_repo, remove_repo


def quiet(_msg):
    pass


class ReviewFixesTest(unittest.TestCase):
    def setUp(self):
        self.repo = make_repo()

    def tearDown(self):
        remove_repo(self.repo)

    def start(self, main_steps, critic_steps, main_name="fake-main", critic_name="fake-critic", **cfg):
        main, critic = FakeAgent(main_name, main_steps), FakeAgent(critic_name, critic_steps)
        orch = Orchestrator(main, critic, log=quiet)
        return orch.start(self.repo, "feature", st.LoopConfig(**cfg)), main, critic, orch

    # 1. a renamed protected file must not slip through
    def test_renaming_a_protected_file_is_caught(self):
        (self.repo / ".github" / "workflows").mkdir(parents=True)
        (self.repo / ".github/workflows/ci.yml").write_text("on: push\n" * 5)
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "ci")

        def rename(repo: Path, prompt: str) -> AgentResult:
            os.rename(repo / ".github/workflows/ci.yml", repo / "disabled_ci.yml")
            return AgentResult(ok=True, data={"summary": "", "files_changed": [], "tests_run": "", "finding_responses": []})
        state, *_ = self.start([rename], [])
        self.assertEqual(state.status, st.GUARDRAIL)
        self.assertTrue((self.repo / ".github/workflows/ci.yml").exists())

    # 2. HEAD and branch are checked before discarding, even when the agent failed
    def test_failed_main_agent_that_committed_is_a_guardrail_stop_and_is_undone(self):
        def commit_then_fail(repo: Path, prompt: str) -> AgentResult:
            (repo / "x.py").write_text("x\n")
            git(repo, "add", ".")
            git(repo, "commit", "-qm", "sneaky")
            return AgentResult(ok=False, error="timed out")
        state, *_ = self.start([commit_then_fail], [])
        self.assertEqual(state.status, st.GUARDRAIL)
        self.assertEqual(gitops.head(self.repo), state.base_commit)
        self.assertFalse((self.repo / "x.py").exists())

    def test_failed_main_agent_that_switched_branch_leaves_that_branch_alone(self):
        def switch_then_fail(repo: Path, prompt: str) -> AgentResult:
            git(repo, "switch", "-q", "main")
            (repo / "wip.py").write_text("x\n")
            return AgentResult(ok=False, error="crashed")
        state, *_ = self.start([switch_then_fail], [])
        self.assertEqual(state.status, st.GUARDRAIL)
        self.assertIn("switched branches", state.status_detail)
        self.assertTrue((self.repo / "wip.py").exists())  # nothing was reset on main

    # 3. a failed commit is not treated as ready for review on resume
    def test_resume_after_failed_commit_runs_the_main_agent_again(self):
        # The loop runs no hooks, so make the commit itself fail (as a full disk would).
        with mock.patch.object(gitops, "commit", side_effect=gitops.GitError("git commit failed")):
            state, main, critic, orch = self.start([main_writes({"app.py": "x\n"})], [])
        self.assertEqual(state.status, st.ERROR)
        self.assertFalse(state.iterations[0].ready_for_review)

        gitops.discard_uncommitted(self.repo)
        main.steps = [main_writes({"app.py": "x\n"})]
        critic.steps = [critic_says()]
        resumed = orch.resume(st.load(self.repo, state.run_id), rounds=1)
        self.assertEqual(resumed.status, st.APPROVED)
        self.assertEqual(len(main.prompts), 2)  # the main step ran again instead of reviewing nothing

    # 4. Ctrl-C kills the agent's process group
    def test_interrupt_kills_the_agent(self):
        pid_file = Path(tempfile.mkdtemp()) / "pid"
        child = f"import os, time; open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
        real_communicate = subprocess.Popen.communicate

        def interrupted(self, input=None, timeout=None):
            if timeout is not None:
                for _ in range(100):
                    if pid_file.exists() and pid_file.read_text():
                        break
                    subprocess.run(["sleep", "0.05"])
                raise KeyboardInterrupt
            return real_communicate(self, input=input, timeout=timeout)

        with mock.patch.object(subprocess.Popen, "communicate", interrupted):
            with self.assertRaises(KeyboardInterrupt):
                run_process([sys.executable, "-c", child], cwd=Path("."), stdin=None, timeout_s=30)
        with self.assertRaises(ProcessLookupError):
            os.kill(int(pid_file.read_text()), 0)

    # 5. a trailing slash protects a whole folder
    def test_trailing_slash_pattern(self):
        self.assertTrue(guardrails.protected_violations(["infra/main.tf"], ["infra/"]))

    # 6. secrets are never written to state, report or terminal
    def test_secret_value_is_not_recorded(self):
        secret = "AKIAABCDEFGHIJKLMNOP"
        state, *_ = self.start([main_writes({"config.py": f"KEY = '{secret}'\n"})], [])
        self.assertEqual(state.status, st.GUARDRAIL)
        folder = st.run_dir(self.repo, state.run_id)
        for name in ("state.json", "report.md"):
            self.assertNotIn(secret, (folder / name).read_text())
        self.assertIn("config.py", " ".join(state.iterations[0].events))

    # 7. timed-out test output is text, and a bad --test-cmd is rejected up front
    def test_test_command_timeout_output_is_text(self):
        cmd = f"{sys.executable} -c \"print('partial', flush=True); import time; time.sleep(5)\""
        report = Orchestrator._run_tests(self.repo, cmd, timeout_s=1)
        self.assertEqual(report["exit_code"], 124)
        self.assertIn("partial", report["output_tail"])
        self.assertNotIn("b'", report["output_tail"])

    def test_bad_test_command_is_rejected_before_starting(self):
        for bad in ("   ", "pytest -k 'foo"):
            with self.assertRaises(LoopError):
                self.start([], [], test_cmd=bad)
        self.assertEqual(gitops.current_branch(self.repo), "main")  # no branch was created

    # 8. different test failures are not a stall
    def test_different_test_failures_do_not_stall(self):
        a = [{"severity": "critical", "file": "", "title": "The test command fails: t", "details": "test_a failed", "source": "orchestrator"}]
        b = [{"severity": "critical", "file": "", "title": "The test command fails: t", "details": "test_b failed", "source": "orchestrator"}]
        self.assertFalse(guardrails.is_stalled(a, b))
        self.assertTrue(guardrails.is_stalled(a, a))

    # 9. resume uses the --repo given now
    def test_resume_uses_the_repo_path_given(self):
        state, *_ = self.start([main_writes({"app.py": "x\n"})], [critic_says(finding("critical"))],
                               main_name="claude", critic_name="codex", max_iterations=1)
        path = st.run_dir(self.repo, state.run_id) / "state.json"
        data = json.loads(path.read_text())
        data["repo"] = "/nonexistent/old/location"
        path.write_text(json.dumps(data))

        fakes = {"claude": FakeAgent("claude", [main_writes({"app.py": "y\n"})]), "codex": FakeAgent("codex", [critic_says()])}
        with mock.patch.object(cli, "make_agent", side_effect=lambda n: fakes[n]), \
             mock.patch("ai_loop.orchestrator._default_log", quiet), mock.patch("sys.stdout"):
            code = cli.main(["resume", state.run_id, "--repo", str(self.repo)])
        self.assertEqual(code, 0)
        self.assertEqual(st.load(self.repo, state.run_id).status, st.APPROVED)

    # 10. a stale Codex answer file is never read
    def test_stale_codex_answer_is_removed(self):
        class FakeCodex(CodexAgent):
            def resolve_binary(self):
                return "/usr/bin/true"  # exits 0 without writing an answer
        log_dir = Path(tempfile.mkdtemp())
        (log_dir / "critic.answer.json").write_text(json.dumps({"summary": "stale", "verdict": "approve", "findings": []}))
        result = FakeCodex().run("critic", "prompt", AgentContext(self.repo, log_dir, 30))
        self.assertFalse(result.ok)
        self.assertIn("no final answer", result.error)

    # 11. non-UTF-8 files don't crash staging
    def test_non_utf8_file_can_be_staged(self):
        (self.repo / "latin.txt").write_bytes("caf\xe9\n".encode("latin-1"))
        change = gitops.stage_all(self.repo)
        self.assertEqual(change.files, ["latin.txt"])


if __name__ == "__main__":
    unittest.main()
