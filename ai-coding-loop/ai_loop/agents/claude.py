"""Claude Code (`claude -p`).

Main role: file tools limited to the repository (`Edit(./**)`, `Write(./**)`),
Bash runs inside Claude Code's OS sandbox (writes only to the repo and temp
folders), and `dontAsk` denies anything not allowed. Verified: writes outside
the repo, by shell or by the Write tool, are blocked.

Critic role: read tools and read-only git commands only; edits and
`git --output` are denied.
"""

from __future__ import annotations

import json
import re

from ai_loop.agents.base import CRITIC, MAIN, AgentContext, AgentResult, CLIAgent, Invocation, ProcessOutput, extract_json_object, tail
from ai_loop.schemas import CRITIC_SCHEMA, MAIN_SCHEMA

SANDBOX_SETTINGS = {"sandbox": {"enabled": True, "autoAllowBashIfSandboxed": True, "allowUnsandboxedCommands": False}}
# The critic is sandboxed too, but its commands still need to match its read-only allowlist.
CRITIC_SANDBOX_SETTINGS = {"sandbox": {"enabled": True, "autoAllowBashIfSandboxed": False, "allowUnsandboxedCommands": False}}

MAIN_ALLOWED = ["Read", "Grep", "Glob", "Bash", "Edit(./**)", "Write(./**)"]
GIT_MUTATIONS = ["commit", "push", "reset", "checkout", "switch", "rebase", "merge", "branch", "stash", "tag", "clean", "restore", "remote", "config", "update-ref", "symbolic-ref", "pull", "fetch", "update-index"]
# .git is inside ./ but must stay off limits: hooks and config make git run commands.
MAIN_DISALLOWED = (["NotebookEdit", "WebFetch", "WebSearch", "Edit(./.git)", "Write(./.git)", "Edit(./.git/**)", "Write(./.git/**)"]
                   + [f"Bash(git {cmd}:*)" for cmd in GIT_MUTATIONS])

CRITIC_ALLOWED = ["Read", "Grep", "Glob"] + [f"Bash(git {cmd}:*)" for cmd in ("diff", "log", "show", "status", "blame", "merge-base")]
CRITIC_DISALLOWED = ["Edit", "Write", "NotebookEdit", "WebFetch", "WebSearch", "Bash(git *--output*)", "Bash(git *--out*)", "Bash(git *{*)", "Bash(git *'*)", "Bash(git *\"*)"]

AUTH_ERROR = re.compile(r"failed to authenticate|not logged in|invalid api key|please run /login", re.I)


class ClaudeAgent(CLIAgent):
    name = "claude"
    binary = "claude"

    def build(self, role: str, prompt: str, ctx: AgentContext) -> Invocation:
        schema = MAIN_SCHEMA if role == MAIN else CRITIC_SCHEMA
        argv = [self.resolve_binary() or self.binary, "-p", prompt,
                "--output-format", "json",
                "--json-schema", json.dumps(schema),
                "--permission-mode", "dontAsk",
                "--no-session-persistence"]
        if role == MAIN:
            argv += ["--allowedTools", ",".join(MAIN_ALLOWED),
                     "--disallowedTools", ",".join(MAIN_DISALLOWED),
                     "--settings", json.dumps(SANDBOX_SETTINGS)]
        elif role == CRITIC:
            argv += ["--allowedTools", ",".join(CRITIC_ALLOWED),
                     "--disallowedTools", ",".join(CRITIC_DISALLOWED),
                     "--settings", json.dumps(CRITIC_SANDBOX_SETTINGS)]
        else:
            raise ValueError(f"unknown role {role}")
        if ctx.model:
            argv += ["--model", ctx.model]
        if ctx.max_budget_usd:
            argv += ["--max-budget-usd", str(ctx.max_budget_usd)]
        return Invocation(argv=argv)

    def parse(self, role: str, out: ProcessOutput, ctx: AgentContext) -> AgentResult:
        try:
            envelope = json.loads(out.stdout)
        except ValueError:
            return AgentResult(ok=False, error=f"claude exited {out.returncode} without JSON output: {tail(out.stderr or out.stdout)}")
        if not isinstance(envelope, dict):
            return AgentResult(ok=False, error=f"claude printed JSON that isn't an object: {tail(out.stdout, 3)}")
        text = str(envelope.get("result") or "")
        cost = envelope.get("total_cost_usd")
        # Claude reports auth failures as a 'successful' result with almost no turns.
        if AUTH_ERROR.search(text) and int(envelope.get("num_turns") or 0) <= 1:
            return AgentResult(ok=False, error=f"claude is not logged in ({text.strip()}). Run `claude` and /login.", cost_usd=cost)
        if envelope.get("is_error") or out.returncode != 0:
            return AgentResult(ok=False, error=f"claude failed: {text or tail(out.stderr)}", text=text, cost_usd=cost)
        data = envelope.get("structured_output")
        if not isinstance(data, dict):
            data = extract_json_object(text)
        return AgentResult(ok=True, data=data, text=text, cost_usd=cost)
