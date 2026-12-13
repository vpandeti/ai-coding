"""Command line: ai-loop run | resume | status | agents."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import List, Optional

from ai_loop import gitops, guardrails, report, state as st
from ai_loop.agents.base import AgentContext
from ai_loop.agents import AGENTS, CRITIC, MAIN, agent_name, make_agent
from ai_loop.orchestrator import LoopError, Orchestrator

EXIT_CODES = {
    st.APPROVED: 0,
    st.MAX_ITERATIONS: 3,
    st.STALLED: 5,
    st.GUARDRAIL: 4,
    st.AGENT_ERROR: 6,
    st.NO_CHANGES: 7,
    st.ERROR: 1,
}


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ai-loop", description="Build a feature with one AI coding agent while a different one reviews it.")
    sub = p.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="start a new loop")
    run.add_argument("--repo", default=".", help="target git repository (default: current directory)")
    run.add_argument("--main", required=True, help="agent that writes the code: claude, codex or antigravity")
    run.add_argument("--critic", required=True, help="agent that reviews it (must differ from --main)")
    task = run.add_mutually_exclusive_group(required=True)
    task.add_argument("--task", help="the feature request")
    task.add_argument("--task-file", help="file containing the feature request")
    run.add_argument("--max-iterations", type=int, default=3, help="iteration limit (default 3)")
    run.add_argument("--test-cmd", help="command run on the committed code after each iteration, e.g. 'python3 -m pytest -q'")
    run.add_argument("--test-timeout", type=int, default=600, help="seconds (default 600)")
    run.add_argument("--timeout", type=int, default=1800, help="seconds per agent call (default 1800)")
    run.add_argument("--protect", action="append", default=[], metavar="GLOB", help="extra path the main agent must not touch (repeatable)")
    run.add_argument("--max-files", type=int, default=50, help="max files changed per iteration (default 50)")
    run.add_argument("--max-lines", type=int, default=2000, help="max lines changed per iteration (default 2000)")
    run.add_argument("--main-model", help="model for the main agent")
    run.add_argument("--critic-model", help="model for the critic")
    run.add_argument("--max-budget-usd", type=float, help="spending cap per Claude call")
    run.add_argument("--branch", help="branch to create (default ai-loop/<run-id>)")
    run.add_argument("--dry-run", action="store_true", help="show the agent commands and checks, change nothing")

    res = sub.add_parser("resume", help="run more rounds of an existing loop")
    res.add_argument("run_id", nargs="?", help="run id (default: the latest run)")
    res.add_argument("--repo", default=".")
    res.add_argument("--rounds", type=int, default=1, help="extra iterations (default 1)")
    res.add_argument("--timeout", type=int, help="override seconds per agent call")
    res.add_argument("--force", action="store_true", help="resume a run that is marked as running (after a crash)")

    stat = sub.add_parser("status", help="show runs in a repository")
    stat.add_argument("run_id", nargs="?")
    stat.add_argument("--repo", default=".")

    sub.add_parser("agents", help="show which agent CLIs are installed")
    return p


def _require_available(*names: str) -> None:
    missing = [n for n in names if not make_agent(n).is_available()]
    if missing:
        raise LoopError(f"not installed or not on PATH: {', '.join(missing)}")


def _latest_run(repo: Path) -> st.RunState:
    runs = st.list_runs(repo)
    if not runs:
        raise LoopError("no runs in this repository")
    return runs[-1]


def cmd_run(args: argparse.Namespace) -> int:
    main_name, critic_name = agent_name(args.main), agent_name(args.critic)
    guardrails.validate_agent_pair(main_name, critic_name)
    if args.task_file is not None:
        if not args.task_file:
            raise ValueError("--task-file is empty: give the path of a file with the feature request")
        task = Path(args.task_file).read_text()
    else:
        task = args.task
    if not (task or "").strip():
        raise ValueError("the feature request is empty")
    config = st.LoopConfig(
        max_iterations=args.max_iterations, timeout_s=args.timeout, test_cmd=args.test_cmd,
        test_timeout_s=args.test_timeout, protected=args.protect, max_files=args.max_files,
        max_lines=args.max_lines, main_model=args.main_model, critic_model=args.critic_model,
        max_budget_usd=args.max_budget_usd,
    )
    if args.dry_run:
        repo = gitops.toplevel(Path(args.repo))
        print(f"repo:     {repo} (branch {gitops.current_branch(repo) or 'detached'}, {'clean' if gitops.is_clean(repo) else 'DIRTY'})")
        main_ctx = AgentContext(repo, Path("<run-dir>"), config.timeout_s, config.main_model, config.max_budget_usd)
        critic_ctx = AgentContext(repo, Path("<run-dir>"), config.timeout_s, config.critic_model, config.max_budget_usd)
        print(f"main:     {main_name}: {' '.join(make_agent(main_name).describe(MAIN, main_ctx))}")
        print(f"critic:   {critic_name}: {' '.join(make_agent(critic_name).describe(CRITIC, critic_ctx))}")
        print(f"protect:  {', '.join(list(guardrails.DEFAULT_PROTECTED) + args.protect)}")
        print(f"limits:   {config.max_iterations} iterations, {config.max_files} files / {config.max_lines} lines per iteration, {config.timeout_s}s per agent call")
        print(f"tests:    {config.test_cmd or '(none)'}")
        return 0
    _require_available(main_name, critic_name)
    orch = Orchestrator(make_agent(main_name), make_agent(critic_name))
    state = orch.start(Path(args.repo), task, config, branch=args.branch)
    print("\n".join(report.summary_lines(state)))
    return EXIT_CODES.get(state.status, 1)


def cmd_resume(args: argparse.Namespace) -> int:
    repo = gitops.toplevel(Path(args.repo))
    state = st.load(repo, args.run_id) if args.run_id else _latest_run(repo)
    state.repo = str(repo)  # use the path given now: the repo may have moved, or this is another worktree
    if args.timeout:
        state.config.timeout_s = args.timeout
    _require_available(state.main_agent, state.critic_agent)
    orch = Orchestrator(make_agent(state.main_agent), make_agent(state.critic_agent))
    state = orch.resume(state, rounds=args.rounds, force=args.force)
    print("\n".join(report.summary_lines(state)))
    return EXIT_CODES.get(state.status, 1)


def cmd_status(args: argparse.Namespace) -> int:
    repo = gitops.toplevel(Path(args.repo))
    if args.run_id:
        state = st.load(repo, args.run_id)
        print("\n".join(report.summary_lines(state)))
        print(f"Report:  {st.run_dir(repo, state.run_id) / 'report.md'}")
        return 0
    runs = st.list_runs(repo)
    if not runs:
        print("no runs")
    for r in runs:
        print(f"{r.run_id}  {r.status:<20} {r.main_agent}->{r.critic_agent}  {len(r.iterations)} iteration(s)  {r.branch}")
    return 0


def cmd_agents(_: argparse.Namespace) -> int:
    for name in AGENTS:
        agent = make_agent(name)
        print(f"{name:<12} {'installed' if agent.is_available() else 'missing'}")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    args = _parser().parse_args(argv)
    handlers = {"run": cmd_run, "resume": cmd_resume, "status": cmd_status, "agents": cmd_agents}
    try:
        return handlers[args.command](args)
    except (LoopError, guardrails.GuardrailError, gitops.GitError, FileNotFoundError, ValueError) as exc:
        print(f"ai-loop: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("ai-loop: interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
