"""One regression test per finding fixed from the fourth Antigravity review of ai-coding-loop."""

import shutil
import tempfile
import unittest
from pathlib import Path

from ai_loop import gitops, guardrails, state as st
from ai_loop.agents.base import AgentContext, AgentResult, CLIAgent, Invocation
from ai_loop.agents.claude import MAIN_DISALLOWED
from ai_loop.orchestrator import Orchestrator
from tests.helpers import FakeAgent, critic_says, git, main_writes, make_repo, remove_repo


def quiet(_msg):
    pass


class ReviewFixes4Test(unittest.TestCase):
    def setUp(self):
        self.repo = make_repo()
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        remove_repo(self.repo)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def start(self, main_steps, critic_steps, repo=None, **cfg):
        main, critic = FakeAgent("fake-main", main_steps), FakeAgent("fake-critic", critic_steps)
        orch = Orchestrator(main, critic, log=quiet)
        return orch.start(repo or self.repo, "feature", st.LoopConfig(**cfg)), main, critic, orch

    # 1. in a linked worktree, rewriting the `.git` file is caught and can't redirect the loop
    def test_rewritten_dotgit_file_in_worktree(self):
        wt = self.tmp / "wt"
        git(self.repo, "worktree", "add", "-q", str(wt), "-b", "wt")
        original = (wt / ".git").read_bytes()

        def redirect(repo, prompt):
            (repo / ".git").write_text(f"gitdir: {self.tmp / 'evil-git'}\n")
            return main_writes({"a.py": "x\n"})(repo, prompt)
        state, *_ = self.start([redirect], [critic_says()], repo=wt)
        self.assertEqual(state.status, st.GUARDRAIL)
        self.assertIn(".git", state.status_detail)
        self.assertEqual((wt / ".git").read_bytes(), original)
        self.assertIn("Write(./.git)", MAIN_DISALLOWED)

    def test_pinned_git_ignores_a_rewritten_dotgit_file(self):
        gitops.pin(self.repo)
        head = gitops.head(self.repo)
        real = self.repo / ".git"
        moved = self.tmp / "real-git"
        real.rename(moved)
        try:
            gitops._PINNED[str(self.repo)] = (str(moved), str(self.repo))
            (self.repo / ".git").write_text("gitdir: /nonexistent\n")
            self.assertEqual(gitops.head(self.repo), head)  # the file is never read
        finally:
            (self.repo / ".git").unlink()
            moved.rename(real)
            gitops._PINNED.pop(str(self.repo), None)

    # 2. restoring refs never follows a symbolic ref
    def test_new_symbolic_ref_is_removed_without_touching_its_target(self):
        before = gitops.refs(self.repo)
        git(self.repo, "symbolic-ref", "refs/tags/x", "refs/heads/main")
        gitops.restore_refs(self.repo, before, gitops.refs(self.repo), skip="")
        self.assertEqual(gitops.refs(self.repo), before)

    def test_repointed_symbolic_ref_is_restored_as_symbolic(self):
        git(self.repo, "branch", "dev")
        git(self.repo, "symbolic-ref", "refs/tags/current", "refs/heads/main")
        before = gitops.refs(self.repo)
        dev = git(self.repo, "rev-parse", "dev").strip()
        git(self.repo, "symbolic-ref", "refs/tags/current", "refs/heads/dev")
        gitops.restore_refs(self.repo, before, gitops.refs(self.repo), skip="")
        self.assertEqual(gitops.refs(self.repo), before)
        self.assertEqual(git(self.repo, "rev-parse", "dev").strip(), dev)

    # 3. form feeds and bare carriage returns can't forge a diff header
    def test_line_separators_in_content_do_not_hide_secrets(self):
        for sep in ("\x0c", "\r", " "):
            (self.repo / "config.py").write_text(f'# {sep}diff --git a/x b/x\nAWS_KEY = "AKIAABCDEFGHIJKLMNOP"\n')
            change = gitops.stage_all(self.repo)
            self.assertTrue(guardrails.scan_secrets(change.added_lines), repr(sep))
            gitops.discard_uncommitted(self.repo)

    # 4. a clean run with a prose answer is not a failure
    def test_prose_answer_stays_ok(self):
        class Prose(CLIAgent):
            name = "prose"
            def build(self, role, prompt, ctx):
                return Invocation(argv=["/usr/bin/true"])
            def parse(self, role, out, ctx):
                return AgentResult(ok=True, data=None, text="All done.")
        result = Prose().run("main", "p", AgentContext(self.repo, self.tmp / "log", 30))
        self.assertTrue(result.ok)
        self.assertIsNone(result.data)

    def test_prose_main_answer_keeps_the_change_and_prose_critic_is_retried(self):
        def prose_main(repo, prompt):
            (repo / "a.py").write_text("x\n")
            return AgentResult(ok=True, data=None, text="All done.")
        def prose_critic(repo, prompt):
            return AgentResult(ok=True, data=None, text="Looks good.")
        state, _, critic, _ = self.start([prose_main], [prose_critic, critic_says()])
        self.assertEqual(state.status, st.APPROVED)
        self.assertEqual(state.iterations[0].files_changed, ["a.py"])
        self.assertEqual(len(critic.prompts), 2)

    # 5. nested git repos left behind are removed too
    def test_discard_removes_nested_repos(self):
        git(self.repo, "init", "-q", str(self.repo / "scratch"))
        gitops.discard_uncommitted(self.repo)
        self.assertTrue(gitops.is_clean(self.repo))

    # 7. Ctrl-C during an agent call still restores .git and drops partial edits
    def test_interrupt_restores_git_files_and_discards_edits(self):
        def hook_then_interrupt(repo, prompt):
            hook = repo / ".git" / "hooks" / "pre-commit"
            hook.write_text("#!/bin/sh\nexit 0\n")
            hook.chmod(0o755)
            (repo / "partial.py").write_text("x\n")
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.start([hook_then_interrupt], [])
        self.assertFalse((self.repo / ".git/hooks/pre-commit").exists())
        self.assertTrue(gitops.is_clean(self.repo))

    # 8. gitignored protected files are watched too
    def test_gitignored_env_change_is_restored(self):
        (self.repo / ".gitignore").write_text(".env\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "ignore .env")
        (self.repo / ".env").write_text("A=1\n")

        def edit_env(repo, prompt):
            (repo / ".env").write_text("A=2\n")
            return main_writes({"a.py": "x\n"})(repo, prompt)
        state, *_ = self.start([edit_env], [critic_says()])
        self.assertEqual(state.status, st.GUARDRAIL)
        self.assertIn(".env", state.status_detail)
        self.assertEqual((self.repo / ".env").read_text(), "A=1\n")

    def test_new_gitignored_protected_file_is_removed(self):
        (self.repo / ".gitignore").write_text("*.pem\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "ignore pem")

        def new_key(repo, prompt):
            (repo / "server.pem").write_text("key\n")
            return main_writes({"a.py": "x\n"})(repo, prompt)
        state, *_ = self.start([new_key], [critic_says()])
        self.assertEqual(state.status, st.GUARDRAIL)
        self.assertFalse((self.repo / "server.pem").exists())


if __name__ == "__main__":
    unittest.main()
