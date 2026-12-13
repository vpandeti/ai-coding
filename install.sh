#!/usr/bin/env bash
# install.sh — symlink the skills in this repo into other coding agents' skill folders.
#
# Usage:
#   ./install.sh                     # user-wide: every agent skills folder whose agent is installed
#   ./install.sh --workspace <repo>  # into <repo>/.agents/skills (Codex, Antigravity) and <repo>/.claude/skills (Claude Code)
#   ./install.sh --uninstall [...]   # remove the symlinks this script created
#   ./install.sh --dry-run [...]     # show what would happen
#
# User-wide targets (a target is used only if its agent's home folder exists):
#   Codex:        ~/.agents/skills and the older ~/.codex/skills          (if ~/.codex exists)
#   Antigravity:  ~/.gemini/config/skills and the older ~/.gemini/antigravity/skills
#   Claude Code:  ~/.claude/skills                                        (if ~/.claude exists)
#
# A skill named "<agent>-review" is not installed for <agent> itself
# (Codex skips codex-review, Claude Code skips claude-review, Antigravity skips antigravity-review).

set -euo pipefail

src_dir="$(cd "$(dirname "$0")/skills" && pwd)"
workspace=""
uninstall=false
dry=false

while [[ $# -gt 0 ]]; do
  case "$1" in
    --workspace) workspace="${2:?--workspace needs a path}"; shift 2 ;;
    --uninstall) uninstall=true; shift ;;
    --dry-run) dry=true; shift ;;
    -h|--help) sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

run() { if $dry; then echo "  (dry-run) $*"; else "$@"; fi; }

# Each target is "<agent>|<folder>". <agent> is the agent that reads the folder;
# "shared" means more than one agent reads it (the workspace .agents/skills).
targets=()
if [[ -n "$workspace" ]]; then
  ws="$(cd "$workspace" && pwd)"
  targets+=("shared|$ws/.agents/skills" "claude|$ws/.claude/skills")
else
  if [[ -d "$HOME/.codex" ]]; then
    targets+=("codex|$HOME/.agents/skills" "codex|$HOME/.codex/skills")
  fi
  if [[ -d "$HOME/.gemini" ]]; then
    targets+=("antigravity|$HOME/.gemini/config/skills")
    [[ -d "$HOME/.gemini/antigravity" ]] && targets+=("antigravity|$HOME/.gemini/antigravity/skills")
  fi
  if [[ -d "$HOME/.claude" ]]; then
    targets+=("claude|$HOME/.claude/skills")
  fi
fi

if [[ ${#targets[@]} -eq 0 ]]; then
  echo "No agent folders found (~/.codex, ~/.gemini, ~/.claude). Use --workspace <repo> to install into a project." >&2
  exit 1
fi

for skill in "$src_dir"/*/; do
  skill="${skill%/}"; name="$(basename "$skill")"
  [[ -f "$skill/SKILL.md" ]] || continue
  for entry in "${targets[@]}"; do
    agent="${entry%%|*}"; t="${entry#*|}"; link="$t/$name"
    if [[ "$name" == "$agent-review" ]]; then
      continue  # an agent doesn't need a skill for reviewing with itself
    fi
    if $uninstall; then
      if [[ -L "$link" && "$(readlink "$link")" == "$skill" ]]; then
        run rm "$link"; if $dry; then echo "would remove $link"; else echo "removed  $link"; fi
      fi
      continue
    fi
    if [[ -L "$link" && "$(readlink "$link")" == "$skill" ]]; then
      echo "ok       $link"
    elif [[ -e "$link" || -L "$link" ]]; then
      echo "skipped  $link (something else is already there)" >&2
    else
      run mkdir -p "$t"; run ln -s "$skill" "$link"
      if $dry; then echo "would link $link -> $skill"; else echo "linked   $link -> $skill"; fi
    fi
  done
done

$uninstall || echo "Restart your agents to pick up new skills."
