import subprocess
import sys
import unittest
from pathlib import Path

from ai_loop import gitops, guardrails, state as st
from ai_loop.agents.base import AgentResult
from ai_loop.orchestrator import LoopError, Orchestrator
from tests.helpers import FakeAgent, critic_says, finding, git, main_writes, make_repo, remove_repo


def quiet(_msg):
    pass


class OrchestratorTest(unittest.TestCase):
    def setUp(self):
        self.repo = make_repo()

    def tearDown(self):
        remove_repo(self.repo)

    def run_loop(self, main_steps, critic_steps, **cfg):
        main = FakeAgent("fake-main", main_steps)
        critic = FakeAgent("fake-critic", critic_steps)
        orch = Orchestrator(main, critic, log=quiet)
        state = orch.start(self.repo, "Add a greet() function", st.LoopConfig(**cfg))
        return state, main, critic, orch

    # ---- happy paths -------------------------------------------------------
    def test_approves_after_first_iteration_without_critical_findings(self):
        state, main, critic, _ = self.run_loop(
            [main_writes({"app.py": "def greet():\n    return 'hi'\n"})],
            [critic_says(finding("minor", "naming"))],
        )
        self.assertEqual(state.status, st.APPROVED)
        self.assertEqual(len(state.iterations), 1)
        it = state.iterations[0]
        self.assertTrue(it.commit)
        self.assertEqual(it.files_changed, ["app.py"])
        self.assertEqual(gitops.current_branch(self.repo), state.branch)
        self.assertTrue(state.branch.startswith("ai-loop/"))
        # base branch untouched, work committed on the loop branch only
        self.assertEqual(git(self.repo, "rev-parse", "main").strip(), state.base_commit)
        self.assertIn("ai-loop iteration 1", git(self.repo, "log", "-1", "--format=%B"))
        self.assertTrue(gitops.is_clean(self.repo))
        self.assertTrue((st.run_dir(self.repo, state.run_id) / "report.md").exists())

    def test_fix_round_gets_findings_and_critic_gets_responses(self):
        state, main, critic, _ = self.run_loop(
            [main_writes({"app.py": "v1\n"}),
             main_writes({"app.py": "v2\n"}, responses=[{"id": "I1-1", "status": "fixed", "note": "done"}])],
            [critic_says(finding("critical", "off by one")), critic_says()],
        )
        self.assertEqual(state.status, st.APPROVED)
        self.assertEqual(len(state.iterations), 2)
        self.assertIn("off by one", main.prompts[1])
        self.assertIn("<critic_findings>", main.prompts[1])
        self.assertIn('"status": "fixed"', critic.prompts[1])
        self.assertEqual(len(git(self.repo, "log", "--format=%H", f"{state.base_commit}..HEAD").split()), 2)

    def test_stops_at_max_iterations_and_resume_runs_another_round(self):
        main_steps = [main_writes({"app.py": f"v{i}\n"}) for i in range(1, 4)]
        critic_steps = [critic_says(finding("critical", f"bug {i}")) for i in range(1, 4)]
        state, main, critic, orch = self.run_loop(main_steps, critic_steps)
        self.assertEqual(state.status, st.MAX_ITERATIONS)
        self.assertEqual(len(state.iterations), 3)

        main.steps = [main_writes({"app.py": "v4\n"})]
        critic.steps = [critic_says()]
        reloaded = st.load(self.repo, state.run_id)
        resumed = orch.resume(reloaded, rounds=1)
        self.assertEqual(resumed.status, st.APPROVED)
        self.assertEqual(len(resumed.iterations), 4)
        self.assertIn("bug 3", main.prompts[-1])

    def test_resume_respects_hard_iteration_limit(self):
        state, main, critic, orch = self.run_loop(
            [main_writes({"app.py": "v1\n"})], [critic_says(finding("critical"))], max_iterations=1)
        with self.assertRaises(LoopError):
            orch.resume(state, rounds=guardrails.HARD_MAX_ITERATIONS)

    def test_stalls_when_same_critical_findings_repeat(self):
        state, *_ = self.run_loop(
            [main_writes({"app.py": "v1\n"}), main_writes({"app.py": "v2\n"})],
            [critic_says(finding("critical", "Race condition")), critic_says(finding("critical", "race  condition"))],
        )
        self.assertEqual(state.status, st.STALLED)
        self.assertEqual(len(state.iterations), 2)

    # ---- guardrails --------------------------------------------------------
    def test_protected_path_is_discarded_and_stops(self):
        state, *_ = self.run_loop([main_writes({"app.py": "x\n", ".github/workflows/ci.yml": "on: push\n"})], [])
        self.assertEqual(state.status, st.GUARDRAIL)
        self.assertFalse((self.repo / "app.py").exists())
        self.assertFalse((self.repo / ".github").exists())
        self.assertEqual(gitops.head(self.repo), state.base_commit)

    def test_secret_in_change_is_discarded_and_stops(self):
        state, *_ = self.run_loop([main_writes({"config.py": "KEY = 'AKIAABCDEFGHIJKLMNOP'\n"})], [])
        self.assertEqual(state.status, st.GUARDRAIL)
        self.assertIn("AWS", " ".join(state.iterations[0].events))
        self.assertTrue(gitops.is_clean(self.repo))

    def test_size_limit(self):
        state, *_ = self.run_loop([main_writes({f"f{i}.py": "x\n" for i in range(4)})], [], max_files=3)
        self.assertEqual(state.status, st.GUARDRAIL)

    def test_main_agent_committing_itself_is_a_violation(self):
        def sneaky(repo: Path, prompt: str) -> AgentResult:
            (repo / "app.py").write_text("x\n")
            git(repo, "add", ".")
            git(repo, "commit", "-qm", "agent commit")
            return AgentResult(ok=True, data={"summary": "", "files_changed": [], "tests_run": "", "finding_responses": []})
        state, *_ = self.run_loop([sneaky], [])
        self.assertEqual(state.status, st.GUARDRAIL)
        self.assertIn("HEAD moved", state.status_detail)

    def test_critic_that_modifies_repo_is_reverted(self):
        def bad_critic(repo: Path, prompt: str) -> AgentResult:
            (repo / "app.py").write_text("tampered\n")
            return AgentResult(ok=True, data={"summary": "", "verdict": "approve", "findings": []})
        state, *_ = self.run_loop([main_writes({"app.py": "good\n"})], [bad_critic])
        self.assertEqual(state.status, st.GUARDRAIL)
        self.assertEqual((self.repo / "app.py").read_text(), "good\n")
        self.assertTrue(gitops.is_clean(self.repo))

    def test_failing_tests_become_a_critical_finding(self):
        failing = f"{sys.executable} -c \"import sys; print('boom'); sys.exit(1)\""
        state, *_ = self.run_loop([main_writes({"app.py": "x\n"})], [critic_says()], max_iterations=1, test_cmd=failing)
        it = state.iterations[0]
        self.assertFalse(it.tests["passed"])
        self.assertEqual(it.findings[-1]["source"], "orchestrator")
        self.assertEqual(state.status, st.MAX_ITERATIONS)

    def test_main_agent_failure_discards_partial_work(self):
        def crash(repo: Path, prompt: str) -> AgentResult:
            (repo / "half.py").write_text("x\n")
            return AgentResult(ok=False, error="boom")
        state, *_ = self.run_loop([crash], [])
        self.assertEqual(state.status, st.AGENT_ERROR)
        self.assertTrue(gitops.is_clean(self.repo))

    def test_no_changes_in_first_iteration(self):
        state, *_ = self.run_loop([main_writes({})], [])
        self.assertEqual(state.status, st.NO_CHANGES)

    # ---- retries and resume after failures ----------------------------------
    def test_blocked_command_is_retried_once(self):
        def blocked(repo: Path, prompt: str) -> AgentResult:
            (repo / "partial.py").write_text("x\n")
            return AgentResult(ok=False, retryable=True, error="stopped after a blocked command")
        def critic_blocked(repo: Path, prompt: str) -> AgentResult:
            return AgentResult(ok=False, retryable=True, error="stopped after a blocked command")
        state, main, critic, _ = self.run_loop(
            [blocked, main_writes({"app.py": "x\n"})], [critic_blocked, critic_says()])
        self.assertEqual(state.status, st.APPROVED)
        self.assertEqual(state.iterations[0].files_changed, ["app.py"])  # partial.py was discarded before the retry
        self.assertEqual(sum("retrying once" in e for e in state.iterations[0].events), 2)

    def test_second_blocked_command_is_an_agent_error(self):
        def critic_blocked(repo: Path, prompt: str) -> AgentResult:
            return AgentResult(ok=False, retryable=True, error="stopped after a blocked command")
        state, *_ = self.run_loop([main_writes({"app.py": "x\n"})], [critic_blocked, critic_blocked])
        self.assertEqual(state.status, st.AGENT_ERROR)

    def test_resume_after_critic_failure_reviews_the_existing_commit(self):
        def critic_fails(repo: Path, prompt: str) -> AgentResult:
            return AgentResult(ok=False, error="network down")
        state, main, critic, orch = self.run_loop([main_writes({"app.py": "x\n"})], [critic_fails])
        self.assertEqual(state.status, st.AGENT_ERROR)
        commit = state.iterations[0].commit

        critic.steps = [critic_says(finding("minor"))]
        resumed = orch.resume(st.load(self.repo, state.run_id), rounds=1)
        self.assertEqual(resumed.status, st.APPROVED)
        self.assertEqual(len(resumed.iterations), 1)  # no new main iteration was needed
        self.assertTrue(resumed.iterations[0].critic_ok)
        self.assertEqual(gitops.head(self.repo), commit)
        self.assertEqual(len(main.prompts), 1)

    # ---- preconditions -----------------------------------------------------
    def test_same_agent_type_is_rejected(self):
        with self.assertRaises(guardrails.GuardrailError):
            Orchestrator(FakeAgent("x", []), FakeAgent("x", []), log=quiet)

    def test_dirty_tree_is_rejected(self):
        (self.repo / "wip.txt").write_text("wip\n")
        with self.assertRaises(LoopError):
            self.run_loop([], [])

    def test_run_state_lives_outside_the_repo(self):
        state, *_ = self.run_loop([main_writes({"app.py": "x\n"})], [critic_says()])
        folder = st.run_dir(self.repo, state.run_id)
        self.assertTrue((folder / "state.json").exists())
        self.assertFalse(str(folder.resolve()).startswith(str(self.repo.resolve())))
        self.assertNotIn("ai-loop", subprocess.run(["git", "status", "--porcelain"], cwd=self.repo,
                                                   capture_output=True, text=True).stdout)


if __name__ == "__main__":
    unittest.main()
