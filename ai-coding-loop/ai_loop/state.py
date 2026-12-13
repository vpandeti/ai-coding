"""Run state, saved after every step so a run can be inspected or resumed.

Runs live outside the repository, in ~/.local/state/ai-loop/<repo-id>/<run-id>/
($XDG_STATE_HOME or $AI_LOOP_STATE_DIR if set). Not inside .git: the agents can write
there, and a symlink planted in place of a log file would make the loop, which runs
outside the sandbox, write wherever it points. The agents' sandboxes allow writes only
in the repository and temp folders.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import List, Optional

from ai_loop import gitops

# Run statuses
RUNNING = "running"
APPROVED = "approved"  # the critic found no critical issues
MAX_ITERATIONS = "max_iterations"  # stopped at the iteration limit with critical findings left
STALLED = "stalled"  # same critical findings two rounds in a row
NO_CHANGES = "no_changes"  # the main agent changed nothing
GUARDRAIL = "guardrail_violation"
AGENT_ERROR = "agent_error"
ERROR = "error"


@dataclass
class LoopConfig:
    max_iterations: int = 3
    timeout_s: int = 1800
    test_cmd: Optional[str] = None
    test_timeout_s: int = 600
    protected: List[str] = field(default_factory=list)
    max_files: int = 50
    max_lines: int = 2000
    main_model: Optional[str] = None
    critic_model: Optional[str] = None
    max_budget_usd: Optional[float] = None  # per Claude call


@dataclass
class Iteration:
    number: int
    started_at: float = field(default_factory=time.time)
    main_ok: bool = False
    main_summary: str = ""
    main_tests_run: str = ""
    finding_responses: List[dict] = field(default_factory=list)
    main_error: str = ""
    main_duration_s: float = 0.0
    commit: str = ""
    ready_for_review: bool = False  # main step finished and committed (or a deliberate no-change round)
    files_changed: List[str] = field(default_factory=list)
    lines_added: int = 0
    lines_removed: int = 0
    tests: Optional[dict] = None
    critic_ok: bool = False
    critic_summary: str = ""
    verdict: str = ""
    findings: List[dict] = field(default_factory=list)
    critic_error: str = ""
    critic_duration_s: float = 0.0
    events: List[str] = field(default_factory=list)  # guardrail and orchestrator notes
    cost_usd: float = 0.0


@dataclass
class RunState:
    run_id: str
    repo: str
    branch: str
    base_branch: str
    base_commit: str
    main_agent: str
    critic_agent: str
    task: str
    config: LoopConfig
    status: str = RUNNING
    status_detail: str = ""
    iterations: List[Iteration] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    # ---- derived ----
    def last_review(self) -> Optional[Iteration]:
        for it in reversed(self.iterations):
            if it.critic_ok:
                return it
        return None

    def open_critical(self) -> List[dict]:
        review = self.last_review()
        return [f for f in review.findings if f.get("severity") == "critical"] if review else []

    # ---- persistence ----
    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2)

    @classmethod
    def from_dict(cls, data: dict) -> "RunState":
        data = dict(data)
        data["config"] = LoopConfig(**data["config"])
        data["iterations"] = [Iteration(**it) for it in data.get("iterations", [])]
        return cls(**data)


def state_home() -> Path:
    override = os.environ.get("AI_LOOP_STATE_DIR")
    if override:
        return Path(override)
    xdg = os.environ.get("XDG_STATE_HOME")
    return (Path(xdg) if xdg else Path.home() / ".local" / "state") / "ai-loop"


_ROOTS: dict = {}


def runs_root(repo: Path) -> Path:
    # One folder per repository, shared by its worktrees (same git common dir). Cached, so
    # saving state never needs git (it may not be safe to run once a run has stopped).
    if str(repo) in _ROOTS:
        return _ROOTS[str(repo)]
    common = os.path.realpath(gitops.git_common_dir(repo))
    name = Path(common).parent.name or "repo"
    _ROOTS[str(repo)] = state_home() / f"{name}-{hashlib.sha256(common.encode()).hexdigest()[:12]}"
    return _ROOTS[str(repo)]


def run_dir(repo: Path, run_id: str) -> Path:
    return runs_root(repo) / run_id


def save(state: RunState) -> Path:
    state.updated_at = time.time()
    folder = run_dir(Path(state.repo), state.run_id)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = folder / "state.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(state.to_json())
    tmp.replace(path)
    return path


def load(repo: Path, run_id: str) -> RunState:
    path = run_dir(repo, run_id) / "state.json"
    if not path.exists():
        raise FileNotFoundError(f"no run '{run_id}' in {runs_root(repo)}")
    return RunState.from_dict(json.loads(path.read_text()))


def list_runs(repo: Path) -> List[RunState]:
    root = runs_root(repo)
    if not root.exists():
        return []
    runs = []
    for path in sorted(root.glob("*/state.json")):
        try:
            runs.append(RunState.from_dict(json.loads(path.read_text())))
        except (ValueError, TypeError, KeyError):
            continue
    return sorted(runs, key=lambda r: r.created_at)
