"""The main-critic loop.

Each iteration:
  1. The main agent works (implements the feature, or addresses findings).
  2. Guardrails check what changed: HEAD and branch untouched, no protected
     paths, size limits, no secrets. A violation discards the change and stops.
  3. The orchestrator commits the change on the loop's branch.
  4. The optional test command runs on the committed code.
  5. The critic reviews the whole change read-only. If it modified the repo,
     its changes are discarded and the loop stops.
  6. No critical findings: done. Same critical findings as last round: stalled.
     Otherwise the next iteration starts, up to the iteration limit.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import tempfile
import sys
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from ai_loop import gitops, guardrails, prompts, report, safefs, state as st
from ai_loop.agents.base import CRITIC, MAIN, Agent, AgentContext, AgentResult, run_process
from ai_loop.schemas import CRITIC_SCHEMA, MAIN_SCHEMA, DIMENSION_NAMES, SEVERITIES, validate


def parse_test_cmd(command: str) -> list:
    """Split a test command like a shell would (without running a shell). Raises ValueError if unusable."""
    try:
        argv = shlex.split(command)
    except ValueError as exc:
        raise ValueError(f"cannot parse --test-cmd {command!r}: {exc}") from None
    if not argv:
        raise ValueError("--test-cmd is empty")
    return argv


def _text(value) -> str:
    if value is None:
        return ""
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value)


class LoopError(Exception):
    """A problem that prevents a run from starting or resuming."""


class UnsafeRepo(Exception):
    """A file in .git that makes git run commands was changed and could not be put back.

    Running any git command could now run what the agent planted, outside the sandbox,
    so the loop stops at once without running git again.
    """


def _default_log(message: str) -> None:
    print(f"[ai-loop] {message}", file=sys.stderr, flush=True)


def _slug(text: str, limit: int = 32) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:limit].rstrip("-") or "feature"


class Orchestrator:
    def __init__(self, main: Agent, critic: Agent, log: Callable[[str], None] = _default_log):
        guardrails.validate_agent_pair(main.name, critic.name)
        self.main = main
        self.critic = critic
        self.log = log
        self._branch: Optional[str] = None  # the run's branch: nothing is ever discarded anywhere else
        self._unsafe: Optional[str] = None  # set when .git can't be trusted: no more git commands

    # ------------------------------------------------------------------ entry points
    def start(self, repo: Path, task: str, config: st.LoopConfig, branch: Optional[str] = None) -> st.RunState:
        if not task.strip():
            raise LoopError("the feature request is empty")
        if not 1 <= config.max_iterations <= guardrails.HARD_MAX_ITERATIONS:
            raise LoopError(f"max iterations must be between 1 and {guardrails.HARD_MAX_ITERATIONS}")
        if config.test_cmd is not None:
            try:
                parse_test_cmd(config.test_cmd)
            except ValueError as exc:
                raise LoopError(str(exc)) from None
        repo = gitops.toplevel(repo)
        gitops.pin(repo)
        if not gitops.git(repo, "rev-parse", "--verify", "--quiet", "HEAD", check=False).strip():
            raise LoopError("the repository has no commits yet; make a first commit, then start the loop")
        base_branch = gitops.current_branch(repo)
        if not base_branch:
            raise LoopError("HEAD is detached; check out a branch first")
        if not gitops.is_clean(repo):
            raise LoopError("the working tree has uncommitted changes; commit or stash them first")

        run_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{_slug(task)}"
        branch = branch or f"ai-loop/{run_id}"
        if gitops.branch_exists(repo, branch):
            raise LoopError(f"branch '{branch}' already exists")
        config.protected = list(dict.fromkeys(list(guardrails.DEFAULT_PROTECTED) + list(config.protected)
                                              + self._hooks_folder_pattern(repo)))

        gitops.create_branch(repo, branch)
        state = st.RunState(
            run_id=run_id, repo=str(repo), branch=branch, base_branch=base_branch,
            base_commit=gitops.head(repo), main_agent=self.main.name, critic_agent=self.critic.name,
            task=task, config=config,
        )
        st.save(state)
        self.log(f"run {run_id}: main={self.main.name}, critic={self.critic.name}, branch {branch} (from {base_branch})")
        return self._loop(state, config.max_iterations)

    def resume(self, state: st.RunState, rounds: int = 1, force: bool = False) -> st.RunState:
        repo = Path(state.repo)
        gitops.pin(repo)
        if state.status == st.RUNNING and not force:
            raise LoopError("this run is marked as running; if it crashed, resume with --force")
        if rounds < 1:
            raise LoopError("rounds must be at least 1")
        last = state.iterations[-1] if state.iterations else None
        # The main step committed but the review never finished (the critic failed, crashed
        # or tripped a guardrail): review that commit first.
        pending = last if (last and last.ready_for_review and not last.critic_ok
                           and state.status in (st.AGENT_ERROR, st.ERROR, st.RUNNING, st.GUARDRAIL)) else None
        room = guardrails.HARD_MAX_ITERATIONS - len(state.iterations)
        if rounds > room:
            if not pending:
                raise LoopError(f"that would make {len(state.iterations) + rounds} iterations; the hard limit is {guardrails.HARD_MAX_ITERATIONS}")
            rounds = room  # still review the pending commit, with no room for more main rounds
        if gitops.current_branch(repo) != state.branch:
            raise LoopError(f"check out the run's branch first: git switch {state.branch}")
        if not gitops.is_clean(repo):
            raise LoopError("the working tree has uncommitted changes; commit or stash them first")
        state.status, state.status_detail = st.RUNNING, ""
        st.save(state)
        self.log(f"resuming run {state.run_id} for {rounds} more round(s)" + (f"; first re-running the review of iteration {pending.number}" if pending else ""))
        return self._loop(state, rounds, review_first=pending)

    # ------------------------------------------------------------------ loop
    def _loop(self, state: st.RunState, rounds: int, review_first: Optional[st.Iteration] = None) -> st.RunState:
        self._branch = state.branch
        outcome: Optional[str] = None
        try:
            if review_first:
                outcome = self._review(state, review_first)
                st.save(state)
            for _ in range(0 if outcome else rounds):
                iteration = st.Iteration(number=len(state.iterations) + 1)
                state.iterations.append(iteration)
                st.save(state)
                outcome = self._iteration(state, iteration)
                st.save(state)
                if outcome:
                    break
            if not outcome:
                remaining = len(state.open_critical())
                outcome = st.MAX_ITERATIONS
                state.status_detail = f"{remaining} critical finding(s) left after the iteration limit"
        except gitops.GitError as exc:
            outcome, state.status_detail = st.ERROR, str(exc)
        except UnsafeRepo as exc:
            outcome, state.status_detail = st.GUARDRAIL, str(exc)
        except gitops.UnsafeGitDir as exc:  # found before an agent ran
            outcome, state.status_detail = st.GUARDRAIL, f"{exc}. Check .git by hand before running git in this repo"
        except KeyboardInterrupt:
            outcome, state.status_detail = st.ERROR, "interrupted" + (f"; {self._unsafe}" if self._unsafe else "")
            raise
        finally:
            state.status = outcome or st.ERROR
            st.save(state)
            report.write(state)
            self.log(f"run {state.run_id} finished: {state.status}" + (f" ({state.status_detail})" if state.status_detail else ""))
        return state

    def _iteration(self, state: st.RunState, it: st.Iteration) -> Optional[str]:
        """Run one main + critic iteration. Returns a final status, or None to continue."""
        repo = Path(state.repo)
        cfg = state.config
        previous = self._previous_review(state, it)
        prev_findings = previous.findings if previous else None
        self.log(f"iteration {it.number}: {self.main.name} is " + ("addressing findings" if prev_findings else "implementing the feature"))

        # 1. main agent
        expected_head = gitops.head(repo)
        prompt = prompts.main_prompt(state.task, it.number, cfg.protected, cfg.max_files, cfg.max_lines,
                                     findings=prev_findings, test_report=previous.tests if previous else None)
        ctx = AgentContext(repo, self._log_dir(state, it), cfg.timeout_s, cfg.main_model, cfg.max_budget_usd)
        before = self._snapshot(repo, cfg.protected)
        result, problem = self._call(
            self.main, MAIN, prompt, ctx, it,
            guard=lambda: self._guard(repo, state, expected_head, before, "main agent", it, require_clean=False),
            cleanup=lambda: self._discard(repo, it, "discarded the main agent's partial changes before retrying"))
        it.main_duration_s = result.duration_s
        if problem:
            state.status_detail = problem
            return st.GUARDRAIL
        if not result.ok:
            it.main_error = result.error
            self._discard(repo, it, "discarded the main agent's partial changes after it failed")
            state.status_detail = f"main agent failed: {result.error}"
            return st.AGENT_ERROR
        data = result.data or {}
        problems = validate(data, MAIN_SCHEMA)
        if problems:
            # The answer only describes the work; the critic reviews the code itself. Keep the change.
            it.events.append(f"ignored the main agent's malformed answer ({'; '.join(problems[:3])})")
            data = {}
        it.main_ok = True
        it.main_summary = str(data.get("summary", ""))
        it.main_tests_run = str(data.get("tests_run", ""))
        it.finding_responses = [r for r in data.get("finding_responses", []) if isinstance(r, dict)]

        # 2. guardrails on the main agent's change
        change = gitops.stage_all(repo)
        it.files_changed, it.lines_added, it.lines_removed = change.files, change.lines_added, change.lines_removed
        violations = (guardrails.protected_violations(change.files, cfg.protected)
                      + guardrails.size_violations(len(change.files), change.lines_added + change.lines_removed, cfg.max_files, cfg.max_lines)
                      + guardrails.scan_secrets(change.added_lines)
                      + [f"{p} is a nested git repository (staged as a submodule pointer), so its files can't be checked"
                         for p in change.gitlinks])
        if violations:
            it.events.extend(violations)
            self._discard(repo, it, "discarded the main agent's change because of the guardrail violations above")
            state.status_detail = "; ".join(violations[:3])
            return st.GUARDRAIL

        # 3. commit
        if change.files:
            title = (it.main_summary.strip().splitlines() or ["changes"])[0][:60]
            it.commit = gitops.commit(repo, f"ai-loop iteration {it.number}: {title}\n\n"
                                            f"Main agent: {self.main.name}\nCritic: {self.critic.name}\nRun: {state.run_id}")
            self.log(f"iteration {it.number}: committed {len(change.files)} file(s), +{change.lines_added}/-{change.lines_removed}")
        elif it.number == 1 or not prev_findings:
            state.status_detail = "the main agent made no changes"
            return st.NO_CHANGES
        else:
            it.events.append("the main agent made no changes this iteration")

        it.ready_for_review = True
        st.save(state)
        return self._review(state, it)

    def _review(self, state: st.RunState, it: st.Iteration) -> Optional[str]:
        """Tests and critic for an iteration whose main step is committed. Returns a final status, or None."""
        repo = Path(state.repo)
        cfg = state.config
        previous = self._previous_review(state, it)
        prev_findings = previous.findings if previous else None

        # 4. tests
        if cfg.test_cmd:
            it.tests = self._run_tests(repo, cfg.test_cmd, cfg.test_timeout_s)
            self.log(f"iteration {it.number}: tests {'passed' if it.tests['passed'] else 'FAILED'}")
            if not gitops.is_clean(repo):
                self._discard(repo, it, "the test command left uncommitted files; discarded them")

        # 5. critic, read-only
        self.log(f"iteration {it.number}: {self.critic.name} is reviewing")
        review_head = gitops.head(repo)
        prompt = prompts.critic_prompt(state.task, it.number, state.base_commit, prev_findings,
                                       it.finding_responses, it.main_summary, it.tests)
        ctx = AgentContext(repo, self._log_dir(state, it), cfg.timeout_s, cfg.critic_model, cfg.max_budget_usd)
        before = self._snapshot(repo, cfg.protected)
        result, problem = self._call(
            self.critic, CRITIC, prompt, ctx, it,
            guard=lambda: self._guard(repo, state, review_head, before, "critic", it, require_clean=True),
            cleanup=lambda: self._discard(repo, it, "discarded the critic's changes before retrying"),
            schema=CRITIC_SCHEMA)
        it.critic_duration_s = result.duration_s
        if problem:
            state.status_detail = problem
            return st.GUARDRAIL
        if not result.ok:
            it.critic_error = result.error
            state.status_detail = f"critic failed: {result.error}"
            return st.AGENT_ERROR
        it.critic_error = ""

        data = result.data or {}
        it.critic_ok = True
        it.critic_summary = str(data.get("summary", ""))
        it.findings = self._normalize_findings(data.get("findings", []), it.number)
        if it.tests and not it.tests["passed"] and not any(
            f["severity"] == "critical" and f["dimension"] == "tests" for f in it.findings
        ):
            it.findings.append(self._test_failure_finding(it))
        critical = [f for f in it.findings if f["severity"] == "critical"]
        it.verdict = "approve" if not critical else "request_changes"
        counts = {s: sum(f["severity"] == s for f in it.findings) for s in SEVERITIES}
        self.log(f"iteration {it.number}: {counts['critical']} critical, {counts['major']} major, {counts['minor']} minor")

        # 6. stop conditions
        if not critical:
            state.status_detail = "no critical findings"
            return st.APPROVED
        if previous and guardrails.is_stalled(previous.findings, it.findings):
            state.status_detail = "the critic reported the same critical findings two rounds in a row"
            return st.STALLED
        return None

    def _call(self, agent: Agent, role: str, prompt: str, ctx: AgentContext, it: st.Iteration,
              guard: Callable[[], str], cleanup: Callable[[], None],
              schema: Optional[dict] = None) -> Tuple[AgentResult, str]:
        """Run an agent, retrying once on a transient failure.

        `guard` runs after every attempt, before anything else touches the tree: if the agent
        switched branches or moved refs, there is no retry and its problem is returned.
        """
        result = self._guarded_attempt(agent, role, prompt, ctx, it, schema, guard, cleanup)
        problem = guard()
        if problem or result.ok or not result.retryable:
            return result, problem
        it.events.append(f"{agent.name} ({role}) failed, retrying once: {result.error[:160]}")
        self.log(f"iteration {it.number}: {agent.name} failed ({result.error[:80]}); retrying once")
        cleanup()
        first_duration = result.duration_s
        result = self._guarded_attempt(agent, role, prompt, ctx, it, schema, guard, cleanup)
        result.duration_s += first_duration
        return result, guard()

    def _guarded_attempt(self, agent: Agent, role: str, prompt: str, ctx: AgentContext, it: st.Iteration,
                         schema: Optional[dict], guard: Callable[[], str], cleanup: Callable[[], None]) -> AgentResult:
        try:
            return self._attempt(agent, role, prompt, ctx, it, schema)
        except BaseException:
            # Ctrl-C mid-call: the agent is already killed. Still undo what it did to .git, refs and
            # protected files, and drop its partial edits, before the interrupt ends the run.
            try:
                guard()
                cleanup()
                it.events.append(f"interrupted while {agent.name} ({role}) was running; checked and cleaned up")
            except Exception as exc:  # report (UnsafeRepo included: it skips the cleanup), but let the interrupt win
                it.events.append(f"interrupted; cleanup stopped: {exc}")
            raise

    @staticmethod
    def _attempt(agent: Agent, role: str, prompt: str, ctx: AgentContext, it: st.Iteration,
                 schema: Optional[dict]) -> AgentResult:
        result = agent.run(role, prompt, ctx)
        it.cost_usd += result.cost_usd or 0
        if result.ok and schema is not None:
            problems = validate(result.data, schema)
            if problems:
                return AgentResult(ok=False, retryable=True, text=result.text, cost_usd=result.cost_usd,
                                   duration_s=result.duration_s,
                                   error=f"{agent.name}'s answer doesn't match the expected format: {'; '.join(problems[:5])}")
        return result

    @staticmethod
    def _previous_review(state: st.RunState, it: st.Iteration) -> Optional[st.Iteration]:
        for other in reversed(state.iterations):
            if other.number < it.number and other.critic_ok:
                return other
        return None

    @staticmethod
    def _log_dir(state: st.RunState, it: st.Iteration) -> Path:
        return st.run_dir(Path(state.repo), state.run_id) / f"iter-{it.number}"

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _protected_ignored(repo: Path, patterns: List[str]) -> Dict[str, safefs.Entry]:
        """Gitignored files and symlinks that match the protected patterns (like a local .env).

        `git add -A` skips them, so the staged-change checks never see them. Read without
        following symlinks.
        """
        out = gitops.git(repo, "ls-files", "--others", "--ignored", "--exclude-standard", "-z")
        found = {}
        for p in out.split("\0"):
            if p and guardrails.protected_violations([p], patterns):
                entry = safefs.read_entry(repo / p)
                if entry is not None:
                    found[p] = entry
        return found

    def _snapshot(self, repo: Path, patterns: List[str]) -> dict:
        return {"refs": gitops.refs(repo), "control": gitops.control_snapshot(repo),
                "ignored": self._protected_ignored(repo, patterns), "flags": gitops.index_flags(repo)}

    def _guard(self, repo: Path, state: st.RunState, expected_head: str, before: dict,
               who: str, it: st.Iteration, require_clean: bool) -> str:
        """Check what an agent may not touch, undo what is safe to undo, and return the problem, if any.

        Runs after every attempt, before any retry or cleanup.
        """
        problems = []
        # .git's config, hooks and info first, before any git command could act on them.
        try:
            changed, failed = gitops.restore_control(before["control"])
        except gitops.UnsafeGitDir as exc:
            message = (f"the {who} tampered with .git ({exc}). Do not run git in {repo} until you have "
                       f"checked it by hand: a planted hook, filter or config entry would run")
            it.events.append(message)
            self._unsafe = message
            raise UnsafeRepo(message) from None
        if failed:
            message = (f"the {who} changed git's own files and {', '.join(failed[:5])} could not be restored. "
                       f"Do not run git in {repo} until you have checked and fixed them by hand: "
                       f"a planted hook, filter or config entry would run")
            it.events.append(message)
            self._unsafe = message
            raise UnsafeRepo(message)
        if changed:
            problems.append(f"the {who} changed git's own files: {', '.join(changed[:5])}")
            it.events.append("restored those files")
        current = gitops.current_branch(repo)
        if current != state.branch:
            problems.append(f"the {who} switched branches ({state.branch} -> {current or 'detached HEAD'}); "
                            f"stopped without touching that branch. Check it, then: git switch {state.branch}")
            it.events.extend(problems)
            return "; ".join(problems)
        if gitops.head(repo) != expected_head:
            problems.append(f"the {who} created or rewrote commits (HEAD moved from {expected_head[:12]})")
            gitops.git(repo, "reset", "--quiet", "--hard", expected_head)
            gitops.git(repo, "clean", "-ffdq")
            it.events.append(f"restored the branch to {expected_head[:12]} and discarded the {who}'s changes")
        # Other branches, tags, the stash and remote-tracking refs: `git -C . branch -f main`,
        # `git update-ref` and friends get past command deny lists, but not this.
        moved = gitops.restore_refs(repo, before["refs"], gitops.refs(repo), skip=f"refs/heads/{state.branch}")
        if moved:
            problems.append(f"the {who} changed refs: {', '.join(moved)}")
            it.events.append("restored those refs" + (
                "; a remote-tracking ref changed, so it may have pushed or fetched: check the remote"
                if any(r.startswith("refs/remotes/") for r in moved) else ""))
        flagged = sorted(p for p, tag in gitops.index_flags(repo).items() if before["flags"].get(p) != tag)
        if flagged:
            gitops.clear_index_flags(repo, flagged)  # so the edits they hid show up, and get discarded
            problems.append(f"the {who} told git to ignore edits to tracked files: {', '.join(flagged[:5])}")
        ignored_before = before["ignored"]
        ignored_now = self._protected_ignored(repo, state.config.protected)
        touched = sorted(p for p in set(ignored_before) | set(ignored_now) if ignored_before.get(p) != ignored_now.get(p))
        failed = [p for p in touched if not safefs.restore(repo, p, ignored_before.get(p))]
        if touched:
            problems.append(f"the {who} changed gitignored protected files: {', '.join(touched[:5])}")
            if failed:
                backup = self._backup(ignored_before, failed)
                it.events.append(f"could not safely restore {', '.join(failed[:5])} (a symlink or folder is in the way)"
                                 + (f"; their earlier content is saved in {backup}" if backup else ""))
            else:
                it.events.append("restored those files")
        if require_clean and not gitops.is_clean(repo):
            problems.append(f"the {who} modified the working tree")
        if problems and not gitops.is_clean(repo):
            self._discard(repo, it, f"discarded the {who}'s changes")
        it.events.extend(problems)
        return "; ".join(problems)

    @staticmethod
    def _hooks_folder_pattern(repo: Path) -> List[str]:
        """Protect a hooks folder kept in the working tree (core.hooksPath = .husky, say).

        The loop never runs hooks, but your own next commit would run whatever an agent put there.
        """
        configured = gitops.configured_hooks_path(repo)
        if not configured:
            return []
        folder = os.path.realpath(os.path.join(str(repo), os.path.expanduser(configured)))
        root = os.path.realpath(str(repo))
        if folder == root or not folder.startswith(root + os.sep):
            return []
        return [os.path.relpath(folder, root).replace(os.sep, "/") + "/**"]

    @staticmethod
    def _backup(entries: Dict[str, safefs.Entry], paths: List[str]) -> str:
        """Save the earlier content of files that couldn't be restored, in a new private folder."""
        saved = [p for p in paths if p in entries and entries[p][0] == "file"]
        if not saved:
            return ""
        folder = Path(tempfile.mkdtemp(prefix="ai-loop-protected-"))  # 0700, outside the repo
        for p in saved:
            safefs.restore(folder, p, entries[p])
        return str(folder)

    def _discard(self, repo: Path, it: st.Iteration, note: str) -> None:
        current = gitops.current_branch(repo)
        if self._branch and current != self._branch:
            # Every cleanup path (retry, failure, Ctrl-C) goes through here: never reset another branch.
            it.events.append(f"did not discard anything: {current or 'detached HEAD'} is checked out, not {self._branch}")
            return
        if not gitops.is_clean(repo):
            gitops.discard_uncommitted(repo)
            it.events.append(note)

    @staticmethod
    def _run_tests(repo: Path, command: str, timeout_s: int) -> dict:
        try:
            # Same runner as the agents: its own process group, killed as a whole on timeout,
            # so a child that holds the output open (a pipe, a test server) can't hang the loop.
            out = run_process(parse_test_cmd(command), cwd=repo, stdin=None, timeout_s=timeout_s)
            output, code = out.stdout + out.stderr, out.returncode
            if out.timed_out:
                output += f"\n(timed out after {timeout_s}s)"
                code = 124
        except (OSError, ValueError) as exc:
            output, code = f"could not run the test command: {exc}", 127
        return {"command": command, "exit_code": code, "passed": code == 0,
                "output_tail": "\n".join(output.strip().splitlines()[-40:])}

    @staticmethod
    def _normalize_findings(raw: object, iteration: int) -> List[dict]:
        findings = []
        for i, f in enumerate(raw if isinstance(raw, list) else [], start=1):
            if not isinstance(f, dict):
                continue
            severity = str(f.get("severity", "major")).lower()
            dimension = str(f.get("dimension", "other")).lower()
            try:
                line = int(f.get("line") or 0)
            except (TypeError, ValueError):
                line = 0
            findings.append({
                "id": f"I{iteration}-{i}",
                "severity": severity if severity in SEVERITIES else "major",
                "dimension": dimension if dimension in DIMENSION_NAMES else "other",
                "file": str(f.get("file", "")),
                "line": line,
                "title": str(f.get("title", "")).strip(),
                "details": str(f.get("details", "")).strip(),
                "suggestion": str(f.get("suggestion", "")).strip(),
                "source": "critic",
            })
        return findings

    @staticmethod
    def _test_failure_finding(it: st.Iteration) -> dict:
        return {
            "id": f"I{it.number}-tests", "severity": "critical", "dimension": "tests", "file": "", "line": 0,
            "title": f"The test command fails: {it.tests['command']}",
            "details": f"Exit code {it.tests['exit_code']}. Last output:\n{it.tests['output_tail'][-1500:]}",
            "suggestion": "Make the test command pass.", "source": "orchestrator",
        }
