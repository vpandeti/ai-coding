"""OpenAI Codex CLI (`codex exec`).

Main role: `--sandbox workspace-write`, so shell commands and the patch tool
can write only inside the repository (and temp folders), with no network.
Critic role: `--sandbox read-only`. Verified: writes outside the repo, by
shell or by the patch tool, are rejected.

The prompt goes in on stdin (`-`), and the final answer is written to a file
shaped by `--output-schema`.
"""

from __future__ import annotations

import json
import re

from ai_loop.agents.base import CRITIC, MAIN, AgentContext, AgentResult, CLIAgent, Invocation, ProcessOutput, tail
from ai_loop.schemas import CRITIC_SCHEMA, MAIN_SCHEMA

AUTH_ERROR = re.compile(r"not logged in|run `codex login`|unauthorized", re.I)


class CodexAgent(CLIAgent):
    name = "codex"
    binary = "codex"

    def _paths(self, role: str, ctx: AgentContext):
        return ctx.log_dir / f"{role}.schema.json", ctx.log_dir / f"{role}.answer.json"

    def build(self, role: str, prompt: str, ctx: AgentContext) -> Invocation:
        if role not in (MAIN, CRITIC):
            raise ValueError(f"unknown role {role}")
        schema_path, answer_path = self._paths(role, ctx)
        sandbox = "workspace-write" if role == MAIN else "read-only"
        argv = [self.resolve_binary() or self.binary, "exec",
                "--sandbox", sandbox,
                "--ephemeral",
                "--color", "never",
                "--output-schema", str(schema_path),
                "-o", str(answer_path)]
        if ctx.model:
            argv += ["-m", ctx.model]
        argv.append("-")  # read the prompt from stdin
        schema = MAIN_SCHEMA if role == MAIN else CRITIC_SCHEMA
        return Invocation(argv=argv, stdin=prompt, files={str(schema_path): json.dumps(schema, indent=2)},
                          remove=[str(answer_path)])

    def parse(self, role: str, out: ProcessOutput, ctx: AgentContext) -> AgentResult:
        _, answer_path = self._paths(role, ctx)
        if out.returncode != 0:
            message = tail(out.stderr or out.stdout, 10)
            if AUTH_ERROR.search(message):
                return AgentResult(ok=False, error="codex is not logged in. Run `codex login`.")
            return AgentResult(ok=False, error=f"codex exited {out.returncode}: {message}")
        if not answer_path.exists():
            return AgentResult(ok=False, error="codex wrote no final answer")
        text = answer_path.read_text()
        try:
            data = json.loads(text)
        except ValueError:
            return AgentResult(ok=False, text=text, error="codex's final answer is not valid JSON")
        return AgentResult(ok=True, data=data if isinstance(data, dict) else None, text=text)
