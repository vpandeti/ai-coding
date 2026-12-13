# ai-coding

Skills that let one AI coding agent ask another for a code review.

Also here: [`ai-coding-loop`](ai-coding-loop/), a Python tool that builds a feature with one agent while a different agent reviews each iteration, until no critical findings remain.

| Skill | Use it from | It runs | Requires |
|---|---|---|---|
| [`claude-review`](skills/claude-review/SKILL.md) | Codex, Antigravity | `claude -p "/code-review medium"` (read-only tools only) | [Claude Code](https://docs.claude.com/claude-code), logged in (`claude`, then `/login`) |
| [`codex-review`](skills/codex-review/SKILL.md) | Claude Code, Antigravity | `codex --sandbox read-only review --uncommitted` | [Codex CLI](https://learn.chatgpt.com/docs/codex/cli), logged in (`codex login`) |
| [`antigravity-review`](skills/antigravity-review/SKILL.md) | Claude Code, Codex | `agy -p "<review prompt>" --mode plan --settings '<read-only allowlist>'` | [Antigravity CLI](https://antigravity.google/docs/install?tab=cli), signed in (run `agy` once) |

```
Codex / Antigravity ──▶ claude -p "/code-review …" ──▶ findings (text) ──▶ calling agent triages
Claude / Antigravity ──▶ codex … review …          ──▶ findings (text) ──▶ calling agent triages
Claude / Codex       ──▶ agy -p "…" --mode plan …   ──▶ findings (text) ──▶ calling agent triages
```

All three skills:
- **Run only when you ask** ("get a Claude review of this", "have Codex review my branch"). They never run automatically.
- **Are read-only.** The reviewing agent can read the code but can't change files.
- **Hand the findings back** to the calling agent. It checks each finding against the code and fixes only the confirmed ones you agree to.

Each skill is a single `SKILL.md` holding one fixed command plus triage instructions. There are no scripts. Claude Code and Codex have built-in review commands. Antigravity doesn't, so `antigravity-review` includes its own review prompt and uses per-run permission settings to stay read-only. (Antigravity CLI replaced Gemini CLI in 2026, so this is the skill to use for a Gemini review.)

## Install

```bash
git clone <this repo> && cd ai-coding
./install.sh                       # user-wide, for every agent found on this machine
./install.sh --workspace ~/my-app  # or only for one project
```

| Agent | User-wide folder | Project folder |
|---|---|---|
| Codex | `~/.agents/skills` (and the older `~/.codex/skills`) | `.agents/skills` |
| Antigravity | `~/.gemini/config/skills` (and the older `~/.gemini/antigravity/skills`) | `.agents/skills` |
| Claude Code | `~/.claude/skills` | `.claude/skills` |

- Agents don't get the skill for reviewing with themselves: Codex doesn't get `codex-review`, Claude Code doesn't get `claude-review`, and Antigravity doesn't get `antigravity-review`. The project-level `.agents/skills` folder is the exception. Codex and Antigravity share it, so it holds all three skills.
- The skills are symlinked, so `git pull` updates them. Restart your agents afterwards.
- If Antigravity doesn't see a user-wide skill, install it into the project with `--workspace` instead (a known Antigravity issue).
- Remove the links with `./install.sh --uninstall`. Preview any run with `--dry-run`.

## Use

> Get a Claude review of my uncommitted changes.
> Have Codex review this branch against main.
> Get a Gemini review of my last commit.

- **From Codex:** its default sandbox blocks network access, so it will ask to run `claude` with escalated permissions. Approve that one command.
- **From Claude Code:** it will ask permission to run `codex`, unless you've allowed that command already.

A review takes from about 30 seconds to 10 minutes.
