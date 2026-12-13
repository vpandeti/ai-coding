"""Agent registry."""

from __future__ import annotations

from typing import Dict, Type

from ai_loop.agents.antigravity import AntigravityAgent
from ai_loop.agents.base import CRITIC, MAIN, Agent, AgentContext, AgentResult
from ai_loop.agents.claude import ClaudeAgent
from ai_loop.agents.codex import CodexAgent

AGENTS: Dict[str, Type[Agent]] = {
    "claude": ClaudeAgent,
    "codex": CodexAgent,
    "antigravity": AntigravityAgent,
}
ALIASES = {"agy": "antigravity", "gemini": "antigravity"}


def agent_name(name: str) -> str:
    key = name.strip().lower()
    key = ALIASES.get(key, key)
    if key not in AGENTS:
        raise ValueError(f"unknown agent '{name}' (choose from {', '.join(AGENTS)})")
    return key


def make_agent(name: str) -> Agent:
    return AGENTS[agent_name(name)]()


__all__ = ["AGENTS", "Agent", "AgentContext", "AgentResult", "MAIN", "CRITIC", "agent_name", "make_agent"]
