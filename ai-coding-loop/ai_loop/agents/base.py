"""Common agent interface and the subprocess runner shared by the CLI adapters."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

MAIN = "main"
CRITIC = "critic"


@dataclass
class AgentContext:
    """Everything an agent call needs besides the prompt."""

    repo: Path
    log_dir: Path  # per-iteration folder for prompts and raw output
    timeout_s: int
    model: Optional[str] = None
    max_budget_usd: Optional[float] = None


@dataclass
class AgentResult:
    ok: bool
    data: Optional[dict] = None  # the structured (schema-shaped) final answer
    text: str = ""  # free-text final answer, if any
    error: str = ""
    duration_s: float = 0.0
    cost_usd: Optional[float] = None
    retryable: bool = False  # a transient failure worth one retry (e.g. a blocked command ended the turn)


@dataclass
class Invocation:
    argv: List[str]
    stdin: Optional[str] = None
    # Files the adapter wants written before the call (e.g. a schema file).
    files: Dict[str, str] = field(default_factory=dict)
    # Output files to delete before the call, so a stale answer can never be read.
    remove: List[str] = field(default_factory=list)


@dataclass
class ProcessOutput:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool
    duration_s: float


class Agent:
    """An AI coding agent that can play the main or the critic role."""

    name = "agent"

    def is_available(self) -> bool:
        raise NotImplementedError

    def describe(self, role: str, ctx: Optional[AgentContext] = None) -> List[str]:
        """The command line for a role, with the prompt elided (for --dry-run and logs)."""
        raise NotImplementedError

    def run(self, role: str, prompt: str, ctx: AgentContext) -> AgentResult:
        raise NotImplementedError


class CLIAgent(Agent):
    """An agent driven through a non-interactive CLI call."""

    binary = ""

    def resolve_binary(self) -> Optional[str]:
        return shutil.which(self.binary)

    def is_available(self) -> bool:
        return self.resolve_binary() is not None

    def build(self, role: str, prompt: str, ctx: AgentContext) -> Invocation:
        raise NotImplementedError

    def parse(self, role: str, out: ProcessOutput, ctx: AgentContext) -> AgentResult:
        raise NotImplementedError

    def describe(self, role: str, ctx: Optional[AgentContext] = None) -> List[str]:
        ctx = ctx or AgentContext(repo=Path("."), log_dir=Path("<run-dir>"), timeout_s=1800)
        inv = self.build(role, "<prompt>", ctx)
        argv = [("<json>" if a.startswith("{") and len(a) > 60 else a) for a in inv.argv]
        if inv.stdin is not None:
            argv.append("< <prompt on stdin>")
        return argv

    def run(self, role: str, prompt: str, ctx: AgentContext) -> AgentResult:
        ctx.log_dir.mkdir(parents=True, exist_ok=True)
        inv = self.build(role, prompt, ctx)
        for path in inv.remove:
            Path(path).unlink(missing_ok=True)
        for path, content in inv.files.items():
            Path(path).write_text(content)
        (ctx.log_dir / f"{role}.prompt.txt").write_text(prompt)
        logged_argv = ["<prompt>" if a == prompt else a for a in inv.argv]
        (ctx.log_dir / f"{role}.command.json").write_text(json.dumps(logged_argv, indent=2))

        out = run_process(inv.argv, cwd=ctx.repo, stdin=inv.stdin, timeout_s=ctx.timeout_s)
        (ctx.log_dir / f"{role}.stdout.txt").write_text(out.stdout)
        (ctx.log_dir / f"{role}.stderr.txt").write_text(out.stderr)

        if out.timed_out:
            return AgentResult(ok=False, error=f"{self.name} timed out after {ctx.timeout_s}s", duration_s=out.duration_s)
        result = self.parse(role, out, ctx)
        result.duration_s = out.duration_s
        # A clean run with no parsable answer stays ok with data=None: the orchestrator decides.
        # The main agent's change is kept; the critic's answer fails the schema check and is retried.
        return result


def run_process(argv: List[str], cwd: Path, stdin: Optional[str], timeout_s: int) -> ProcessOutput:
    """Run a command in its own process group so a timeout kills the whole tree."""
    start = time.monotonic()
    proc = subprocess.Popen(
        argv,
        cwd=str(cwd),
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",  # an agent may print bytes from a non-UTF-8 file
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(input=stdin, timeout=timeout_s)
        timed_out = False
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        try:
            stdout, stderr = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            # Something outside the group still holds the pipes; give up on the output.
            _close_pipes(proc)
            stdout, stderr = "", ""
        timed_out = True
    except BaseException:
        # Ctrl-C (or any other error) must not leave the agent running: it is in its own
        # process group, so the terminal's SIGINT never reached it.
        _kill_group(proc)
        _close_pipes(proc)
        raise
    return ProcessOutput(proc.returncode, stdout or "", stderr or "", timed_out, time.monotonic() - start)


def _kill_group(proc: subprocess.Popen) -> None:
    """SIGTERM the agent's process group, then SIGKILL it.

    SIGKILL is sent even if the agent itself exited on SIGTERM: a child that ignored
    SIGTERM would otherwise keep running and hold the output pipes open.
    """
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            return  # the group is gone
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def _close_pipes(proc: subprocess.Popen) -> None:
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        if pipe:
            try:
                pipe.close()
            except OSError:
                pass


def extract_json_object(text: str) -> Optional[dict]:
    """Best-effort: parse a JSON object from free text (whole text, a ```json block, or the outermost braces)."""
    text = text.strip()
    candidates = [text]
    if "```" in text:
        for block in text.split("```")[1::2]:
            candidates.append(block[4:] if block.startswith("json") else block)
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except (ValueError, TypeError):
            continue
        if isinstance(value, dict):
            return value
    return None


def tail(text: str, lines: int = 20) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])
