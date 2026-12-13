"""Test helpers: throwaway git repos and scripted fake agents."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Callable, List, Optional

from ai_loop.agents.base import Agent, AgentContext, AgentResult

Step = Callable[[Path, str], AgentResult]


def make_repo() -> Path:
    path = Path(tempfile.mkdtemp(prefix="ai-loop-test-"))
    for args in (["init", "-q", "-b", "main"], ["config", "user.email", "test@example.com"], ["config", "user.name", "Test"]):
        subprocess.run(["git", *args], cwd=path, check=True)
    (path / "README.md").write_text("# demo\n")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=path, check=True)
    return path


def remove_repo(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


def git(path: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=path, check=True, capture_output=True, text=True).stdout


class FakeAgent(Agent):
    """Runs one scripted step per call; each step may edit the repo and returns a result."""

    def __init__(self, name: str, steps: List[Step]):
        self.name = name
        self.steps = list(steps)
        self.prompts: List[str] = []

    def is_available(self) -> bool:
        return True

    def describe(self, role: str) -> List[str]:
        return [self.name, role]

    def run(self, role: str, prompt: str, ctx: AgentContext) -> AgentResult:
        self.prompts.append(prompt)
        if not self.steps:
            raise AssertionError(f"{self.name} was called more times than scripted")
        return self.steps.pop(0)(ctx.repo, prompt)


def main_writes(files: dict, summary: str = "did work", responses: Optional[list] = None) -> Step:
    def step(repo: Path, prompt: str) -> AgentResult:
        for rel, content in files.items():
            target = repo / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        return AgentResult(ok=True, data={"summary": summary, "files_changed": list(files),
                                          "tests_run": "none", "finding_responses": responses or []})
    return step


def critic_says(*findings: dict, summary: str = "reviewed") -> Step:
    def step(repo: Path, prompt: str) -> AgentResult:
        return AgentResult(ok=True, data={"summary": summary, "verdict": "approve", "findings": list(findings)})
    return step


def finding(severity: str = "critical", title: str = "bug", file: str = "app.py") -> dict:
    return {"severity": severity, "dimension": "correctness", "file": file, "line": 1,
            "title": title, "details": "breaks", "suggestion": "fix it"}
