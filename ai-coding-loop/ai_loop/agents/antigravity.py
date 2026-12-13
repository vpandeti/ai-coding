"""Google Antigravity CLI (`agy -p`).

Main role: `--mode accept-edits` so file edits need no approval, and
`--sandbox` with the `proceed-in-sandbox` tool permission so commands run in
the terminal sandbox. Git commands that change history are denied. Verified:
writes outside the repo, by shell or by the file tool, are denied.

Critic role: plan mode plus per-run settings that switch `auto` mode off and
allow only read-only commands (no newlines, no `--output`). Headless `agy`
denies everything else.

Note: one denied command ends an `agy -p` turn with no output.
"""

from __future__ import annotations

import json
import os
import shutil
from typing import Optional

from ai_loop.agents.base import CRITIC, MAIN, AgentContext, AgentResult, CLIAgent, Invocation, ProcessOutput, extract_json_object, tail
from ai_loop.schemas import CRITIC_SCHEMA, MAIN_SCHEMA

_GIT_MUTATIONS = "commit|push|reset|checkout|switch|rebase|merge|branch|stash|tag|clean|restore|remote|config|update-ref|symbolic-ref|pull|fetch|update-index"
MAIN_SETTINGS = {
    "toolPermission": "proceed-in-sandbox",
    "permissions": {"deny": [f"command(regex:.*\\bgit +({_GIT_MUTATIONS})\\b.*)", "command(regex:.*--output.*)",
                            "command(regex:.*\\.git/(config|hooks|info).*)"]},
}

# Arguments may not contain shell metacharacters, quotes, backslashes or braces: quoting
# or brace expansion could hide a flag like --output from the deny rule.
_READ = r"(git (diff|log|show|status|blame|ls-files|merge-base|rev-parse)|ls|cat|head|tail|wc|echo|pwd|grep)" + r"""( [^;&|`$<>(){}'"\\\n\r]*)?"""
CRITIC_SETTINGS = {
    "agentMode": "",
    "toolPermission": "request-review",
    "permissions": {"allow": [f"command(regex:^{_READ}( && {_READ})*$)"], "deny": ["command(regex:.*--output.*)"]},
}


class AntigravityAgent(CLIAgent):
    name = "antigravity"
    binary = "agy"

    def resolve_binary(self) -> Optional[str]:
        found = shutil.which(self.binary)
        if found:
            return found
        default = os.path.expanduser("~/.local/bin/agy")  # where Google's installer puts it
        return default if os.access(default, os.X_OK) else None

    def build(self, role: str, prompt: str, ctx: AgentContext) -> Invocation:
        if role == MAIN:
            mode_args = ["--mode", "accept-edits", "--sandbox", "--settings", json.dumps(MAIN_SETTINGS)]
            schema = MAIN_SCHEMA
        elif role == CRITIC:
            # --sandbox too: the allowlist is the first fence, the OS sandbox the second.
            mode_args = ["--mode", "plan", "--sandbox", "--settings", json.dumps(CRITIC_SETTINGS)]
            schema = CRITIC_SCHEMA
        else:
            raise ValueError(f"unknown role {role}")
        # -p must be followed directly by the prompt.
        argv = [self.resolve_binary() or self.binary, "-p", prompt, *mode_args,
                "--output-format", "json",
                "--json-schema", json.dumps(schema),
                "--print-timeout", f"{ctx.timeout_s}s"]
        if ctx.model:
            argv += ["--model", ctx.model]
        return Invocation(argv=argv)

    def parse(self, role: str, out: ProcessOutput, ctx: AgentContext) -> AgentResult:
        if "Authentication required" in out.stderr:
            return AgentResult(ok=False, error="agy is not signed in. Run `agy` in a terminal and sign in with Google.")
        try:
            envelope = json.loads(out.stdout)
        except ValueError:
            if "auto-denied" in out.stderr:
                return AgentResult(ok=False, retryable=True, error=f"agy stopped after a blocked command: {tail(out.stderr, 3)}")
            return AgentResult(ok=False, error=f"agy exited {out.returncode} without JSON output: {tail(out.stderr or out.stdout)}")
        if not isinstance(envelope, dict):
            return AgentResult(ok=False, error=f"agy printed JSON that isn't an object: {tail(out.stdout, 3)}")
        status = envelope.get("status")
        text = str(envelope.get("response") or "")
        if status != "SUCCESS" or out.returncode != 0:
            detail = envelope.get("error") or tail(out.stderr, 5)
            return AgentResult(ok=False, text=text, error=f"agy finished with status {status}: {detail}")
        data = envelope.get("structured_output")
        if not isinstance(data, dict):
            data = extract_json_object(text)
        if data is None and "auto-denied" in out.stderr:
            return AgentResult(ok=False, retryable=True, text=text, error=f"agy stopped after a blocked command: {tail(out.stderr, 3)}")
        return AgentResult(ok=True, data=data, text=text)
