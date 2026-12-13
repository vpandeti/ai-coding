"""Checks the orchestrator runs around every agent call.

The agents' own sandboxes are the first line of defense. These checks are the
second: they look at what actually changed in the repository and stop the loop
when something is off.
"""

from __future__ import annotations

import re
from typing import Iterable, List, Sequence, Tuple, Union

# Paths the main agent must not create or modify. A pattern without '/' matches
# a file name anywhere in the tree, like .gitignore.
DEFAULT_PROTECTED = (
    ".github/**",
    ".gitlab-ci.yml",
    ".circleci/**",
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "id_rsa*",
    "id_ed25519*",
    ".gitmodules",
    ".gitattributes",  # can mark files binary, hiding them from line counts and the secret scan
)

SECRET_PATTERNS = (
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private key", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("OpenAI/Anthropic-style key", re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_-]{24,}\b")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b")),
    ("hard-coded credential", re.compile(r"(?i)\b(?:api[_-]?key|secret|passw(?:or)?d|access[_-]?token)\b\s*[:=]\s*['\"][^'\"\s]{12,}['\"]")),
)

# Upper bound on iterations, including extra rounds requested after the limit.
HARD_MAX_ITERATIONS = 10


class GuardrailError(Exception):
    pass


def validate_agent_pair(main: str, critic: str) -> None:
    if main == critic:
        raise GuardrailError(
            f"main and critic are both '{main}'. Use two different agents: the same agent tends to share its own blind spots."
        )


def _glob_to_regex(pattern: str) -> re.Pattern:
    anchored = "/" in pattern.rstrip("/")  # like .gitignore: a '/' before the end anchors the pattern
    if pattern.endswith("/"):
        pattern += "**"  # "infra/" means everything under any infra/ folder
    i, out = 0, []
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    body = "".join(out)
    # DOTALL: a file name may contain a newline, and '.*' must still match across it.
    return re.compile(("^" if anchored else "^(?:.*/)?") + body.lstrip("/") + "$", re.DOTALL)


def protected_violations(paths: Iterable[str], patterns: Sequence[str]) -> List[str]:
    compiled = [(p, _glob_to_regex(p)) for p in patterns]
    hits = []
    for path in paths:
        for pattern, regex in compiled:
            if regex.match(path):
                hits.append(f"{path} (matches protected pattern '{pattern}')")
                break
    return hits


def size_violations(files: int, lines: int, max_files: int, max_lines: int) -> List[str]:
    problems = []
    if files > max_files:
        problems.append(f"{files} files changed in one iteration (limit {max_files})")
    if lines > max_lines:
        problems.append(f"{lines} lines changed in one iteration (limit {max_lines})")
    return problems


def _mask(value: str) -> str:
    return value[:4] + "…" if len(value) > 8 else "…"


def scan_secrets(added_lines: Iterable[Union[str, Tuple[str, str]]]) -> List[str]:
    """Look for credentials in added lines, given as text or (file, text).

    Messages name the kind of secret and the file but never include the value:
    they end up in state.json, report.md and the terminal.
    """
    hits = []
    for item in added_lines:
        file, line = item if isinstance(item, tuple) else ("", item)
        for label, regex in SECRET_PATTERNS:
            match = regex.search(line)
            if match:
                where = f" in {file}" if file else ""
                hits.append(f"possible {label}{where} (starts with '{_mask(match.group(0))}', value hidden)")
                break
    return hits


def finding_fingerprint(finding: dict) -> tuple:
    key = (finding.get("severity"), finding.get("file", ""), " ".join(str(finding.get("title", "")).lower().split()))
    if finding.get("source") == "orchestrator":
        # Test-failure findings share a title; tell different failures apart by their output.
        key += (str(finding.get("details", "")),)
    return key


def is_stalled(previous: List[dict], current: List[dict]) -> bool:
    """True when the critic reports the same critical findings two rounds in a row."""
    prev = {finding_fingerprint(f) for f in previous if f.get("severity") == "critical"}
    curr = {finding_fingerprint(f) for f in current if f.get("severity") == "critical"}
    return bool(curr) and curr == prev
