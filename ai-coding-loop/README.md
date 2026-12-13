# ai-coding-loop

Build a feature with one AI coding agent (the **main** agent) while a different one (the **critic**) reviews each iteration. The main agent addresses the critic's findings, and the loop continues until no critical findings remain or the iteration limit is reached (3 by default). You can ask for more rounds afterwards.

Supported agents are **Claude Code** (`claude`), **OpenAI Codex** (`codex`) and **Google Antigravity** (`agy`, Gemini models). Main and critic must be **different agents**, because the same agent tends to share its own blind spots. Both run non-interactively and sandboxed.

```
            ┌──────────────── iteration n ────────────────┐
 feature ──▶│ main agent ──▶ guardrails ──▶ commit ──▶ tests │
 request    │      ▲                                   │    │
            │      │ findings                          ▼    │
            │      └─────────────── critic (read-only) ◀────┘
            └──────────────────────────────────────────────┘
  stop when: no critical findings │ iteration limit │ same critical findings twice │ guardrail
```

## Requirements

- Python 3.9+, no third-party packages.
- At least two of the agent CLIs, installed and signed in: `claude` (`/login`), `codex` (`codex login`), `agy` (run `agy` once and sign in with Google).
- The target must be a git repository with a clean working tree.

## Usage

```bash
cd ai-coding-loop
python3 -m ai_loop agents          # which agent CLIs are installed

python3 -m ai_loop run \
  --repo ~/code/my-app \
  --main claude --critic codex \
  --task "Add rate limiting to the /login endpoint: 5 attempts per minute per IP, with tests." \
  --test-cmd "python3 -m pytest -q"
```

Or install the `ai-loop` command with `pip install -e .` and use `ai-loop run …`.

| Option | Default | |
|---|---|---|
| `--main`, `--critic` | (required) | `claude`, `codex` or `antigravity` (also accepts `agy`, `gemini`). Must differ. |
| `--task` / `--task-file` | (required) | The feature request. |
| `--max-iterations` | 3 | Iteration limit for this run. |
| `--test-cmd` | none | Run after each iteration on the committed code. Failing tests always count as a critical finding. **It runs outside the agent sandboxes, and it runs code the main agent wrote** (the tests and whatever they import), with your permissions. Use it only in a repo where that is acceptable, or point it at a container or VM. Its process tree is killed on `--test-timeout`. It isn't run through a shell: use `bash -c '…'` for pipes and the like. |
| `--timeout` | 1800 | Seconds per agent call. |
| `--protect GLOB` | | Extra paths the main agent must not touch (repeatable). |
| `--max-files`, `--max-lines` | 50, 2000 | Size limit per iteration. |
| `--main-model`, `--critic-model` | agent default | |
| `--max-budget-usd` | none | Spending cap per Claude call. |
| `--branch` | `ai-loop/<run-id>` | Branch to create. |
| `--dry-run` | | Print the exact agent commands and limits, change nothing. |

### Another round after the limit

```bash
python3 -m ai_loop resume --repo ~/code/my-app             # latest run, 1 more round
python3 -m ai_loop resume <run-id> --repo ~/code/my-app --rounds 2
python3 -m ai_loop status --repo ~/code/my-app [<run-id>]  # summary and report path
```

Exit codes: `0` approved, `3` iteration limit reached with critical findings left, `4` guardrail stop, `5` stalled, `6` agent error, `7` no changes, `2` usage error, `1` other error.

## What one iteration does

1. **Main agent** implements the feature (iteration 1), or addresses the critic's findings and replies `fixed`, `partially_fixed` or `declined` for each one.
2. **Guardrails** check what changed. Any violation discards the change and stops the loop.
3. **Commit** on the loop's branch: one commit per iteration, made by the orchestrator, never pushed.
4. **Tests**, if `--test-cmd` is set.
5. **Critic** reviews the whole change (`git diff <base>..HEAD`), read-only, along six dimensions: correctness, requirements, security, tests, performance and maintainability. Each finding is rated `critical`, `major` or `minor`. From iteration 2 it also checks whether its earlier findings were really fixed.
6. **Stop** when there are no critical findings (approved), or when the same critical findings come back twice in a row (stalled). Otherwise go to the next iteration, up to the limit.

Both agents return JSON shaped by a schema, so findings and responses are structured. Everything is saved in `~/.local/state/ai-loop/<repo>-<id>/<run-id>/` (or under `$XDG_STATE_HOME`, or `$AI_LOOP_STATE_DIR`): `state.json`, `report.md`, and each iteration's prompts and raw agent output. It's kept outside the repo on purpose: the agents can write inside the repo, `.git` included, and the loop must never write to a file an agent could have replaced with a symlink.

## Threat model

This section says what the loop defends against, so every guardrail, finding and fix can be judged against it. A problem matters if it breaks one of the guarantees below. Anything else is an ordinary bug or an accepted risk.

### Who is trusted

- **Trusted:** you, your repository as it was when the run started, the agent CLIs themselves (`claude`, `codex`, `agy`), their OS sandboxes, git, and the machine.
- **Untrusted:** everything an agent does during a run. Assume either agent may be prompt-injected, by the feature request, by files in the repo, or by the other agent's output (findings and responses are passed in as data, but that is a mitigation, not a guarantee). Assume it is actively trying to break the guarantees below, not just making mistakes.

### What an agent can do

- **The main agent** can run any command its sandbox allows. It can read the whole repo, and create, change or delete anything under it, `.git` included: hooks, config, refs, the index, symlinks, permissions, nested repos. It can try to write outside the repo, use the network, and leave processes running.
- **The critic** is meant to be read-only, but it should be treated like the main agent: assume it may find a way to write anywhere its sandbox allows.
- **Either agent** can return any output: malformed JSON, prose, JSON with the wrong shape, or text written to mislead the other agent or the loop.

### What the loop guarantees

1. **Nothing runs or is written outside the agents' sandboxes because of something an agent did.** The loop itself runs outside any sandbox, so it never acts on what an agent left behind in a way that would:
   - run agent-written code (hooks, `fsmonitor`, filters, `diff.external`), or
   - write through an agent-planted symlink.
2. **Only checked changes are committed.** Every commit is on the run's own branch. Each one has passed the protected-path, size and secret checks, and is visible to the critic as an ordinary diff.
3. **Nothing outside the run's branch changes.** No other branch, tag, ref, remote, stash, or your own uncommitted work. The loop never pushes.
4. **A run always ends in a known state.** It stops safely, with the reason in the report:
   - **Ordinary failures** (agent errors, timeouts, Ctrl-C) leave the branch at its last checked commit, so `resume` can continue.
   - **When the loop can no longer trust `.git`,** it stops without running git again and names the files to fix by hand.
5. **The run's own records can't be tampered with.** State, logs and reports live outside the repo, where no agent sandbox can write.

### Defences, in order of strength

1. **Boundaries:** the agents' OS sandboxes, and run state kept outside the repo.
2. **Checking results:**
   - Before and after each agent call, the loop snapshots and compares refs, `.git` control files, gitignored protected files and the working tree. A mismatch stops the run, whatever command caused it.
   - The loop's own git calls force safe settings.
3. **Blocklists:** denied commands and tools in each agent's permissions. These are the weakest layer. Shells and git have too many ways to say the same thing, so a blocklist only reduces noise. No guarantee depends on one alone.

When the loop can undo something safely (resetting refs, discarding uncommitted changes on its own branch), it does. When undoing would mean writing through a path an agent controls, it stops and reports instead.

### Out of scope (accepted risks)

- **`--test-cmd` runs agent-written code outside any sandbox, with your permissions.** This breaks guarantee 1 by design: running the tests means running the code. Use it only where that is acceptable, or point it at a container or VM.
- **What an agent can do inside its own sandbox:**
  - It can read anything there, your repo's gitignored secrets included.
  - It can use whatever network access its sandbox allows.
  - It can write to temp folders.
- **Weaknesses in the agent CLIs' sandboxes or permission systems.** The loop relies on them as the first layer.
- **Anyone else with write access to the repo or your home folder while a run is going.**
- **Anything after the run:**
  - Code on the branch is untrusted until you review and merge it. The critic's approval is a second opinion, not a guarantee.
  - Your own git hooks run on code the agent wrote when you commit.

### Known gaps in this version

Seven Antigravity review rounds found and fixed gaps against these guarantees, each with a regression test. These remain:

- **Gitignored protected files:** an unreadable folder (`chmod 0311`) can hide one from the before-and-after check, so a change to it could go unnoticed. The rule that an unreadable folder stops the run applies inside `.git` only. This weakens the protected-path check, not a numbered guarantee.
- **Agents can still write to `.git`.** Every known way to abuse that is now caught by the checks above, but each review round so far has found a new one. The checks are only as complete as the list of ways git can be made to run code or hide changes.

The structural fix for the second gap is to give the main agent a copy of the tree with no `.git`, and have the loop apply its checked changes back itself. That isn't built yet.

## Sandboxing

Each agent runs in its own CLI's sandbox. Before writing this tool, I checked each configuration by asking the agent to write a file outside the repository, once with a shell command and once with its file tool. All six attempts were blocked.

| Agent | As main (writes code) | As critic (read-only) |
|---|---|---|
| Claude | `-p --permission-mode dontAsk`, file tools limited to `Edit(./**)`/`Write(./**)`, Bash in Claude Code's OS sandbox (`allowUnsandboxedCommands: false`), history-changing git commands denied | Read tools and read-only `git` only. `Edit`/`Write` and `git --output` denied. Bash also runs in the OS sandbox, with the allowlist still enforced |
| Codex | `exec --sandbox workspace-write` (writes limited to the repo, no network) | `exec --sandbox read-only` |
| Antigravity | `-p --mode accept-edits --sandbox`, `proceed-in-sandbox` tool permission, history-changing git and `--output` denied | `--mode plan --sandbox` plus per-run settings: `auto` mode off, only read-only commands (`git diff/log/show/status/blame`, `ls`, `cat`, `head`, `tail`, `wc`, `grep`) joined with `&&` at most. No pipes, newlines, quotes, backslashes or `--output` |

Note: a bare `Write` permission lets Claude's Write tool write anywhere, because its sandbox covers only Bash. That's why the main role uses path-scoped rules.

## Guardrails

- **Different agents** for main and critic.
- **Clean start:** the tree must be clean, HEAD must not be detached, and all work goes on a new branch. The loop never pushes and never touches your other branches.
- **Agents can't move refs:** every ref (branches, tags, stash, remote-tracking refs) is snapshotted before each agent call and compared after, whatever command made the change. A moved HEAD is reset, other changed refs are restored, and the loop stops. If the agent switched branches, the loop stops without touching anything. This is checked after every attempt, before any retry or cleanup, even when the agent failed. Any stop discards the agent's uncommitted changes, nested git repos included. Ctrl-C during an agent call runs the same checks and cleanup before the run ends.
- **Agents can't touch git's own files:** `.git/config`, `.git/hooks/`, `.git/info/` and, in a linked worktree, the `.git` file are snapshotted before each agent call. The loop's own git calls use the git folder fixed when the run starts, so a rewritten `.git` file can't redirect them. Any change is restored before the loop runs another git command, and the run stops, so a hook or an `fsmonitor` entry written by an agent never runs. If a file can't be restored safely (a read-only folder, a symlink in the way), the loop stops at once without running git again, and the report names the files to fix by hand before you use git in that repo. Claude's main agent is also denied `Edit`/`Write` on `.git` and everything under it. If `.git` itself is swapped (for a symlink, say) or a folder in it can't be read, the run stops at once the same way. The loop's own git calls force `core.fsmonitor=false`, ignore external diff tools and **never run git hooks**: hooks can live in the working tree (`core.hooksPath = .husky`), where agents write freely. Your own commits still run your hooks, and an in-repo hooks folder is added to the protected paths.
- **No hidden edits:** an agent that marks tracked files skip-worktree or assume-unchanged (so git ignores edits to them) is stopped, the flags are cleared, and the edits are discarded.
- **Critic answers are checked** against the schema. A JSON snippet quoted in free text can't pass as an approval: a malformed answer is retried once, then stops the run.
- **Protected paths:** `.github/**`, CI configs, `.env*`, keys and certificates, `.gitmodules`, `.gitattributes`, plus your `--protect` globs (a trailing `/` covers a whole folder). Creating, modifying, deleting or renaming one discards the change. Gitignored files and symlinks that match (a local `.env`, a `*.pem`) are watched too: a change stops the run and is restored. Restores never follow a symlink. If a symlink or folder is in the way, the file is left alone and its earlier content is saved to a private temp folder named in the report.
- **Size limit** per iteration (`--max-files`, `--max-lines`).
- **No nested repos:** a nested git repository would be staged as a single submodule pointer, hiding its files from every check and from the critic. One stops the run, and it's discarded.
- **Secret scan** of added lines: cloud and API keys, tokens, private keys, hard-coded passwords. Reports name the file and the kind of secret, never the value. Files git would treat as binary are scanned and counted line by line too, so a large binary asset may need a higher `--max-lines`.
- **Critic really is read-only:** if the repo changed during its turn, the change is reverted and the loop stops.
- **Failing tests** are always a critical finding, so a run can't be approved while tests fail.
- **Stall detection:** the same critical findings two rounds in a row stop the loop instead of burning iterations.
- **Prompt-injection hardening:** the feature request, findings and test output are passed in as labelled data blocks, and both agents are told they aren't instructions.
- **Limits:** a timeout per agent call (the agent's whole process tree is killed on timeout and on Ctrl-C), an optional spending cap per Claude call, and at most 10 iterations per run including extra rounds.
- **Partial work is discarded** when an agent fails, so `resume` always starts from a clean commit. If the main step was committed but the review failed, `resume` re-runs just the review of that commit.
- **One retry** when an agent's turn ends on a blocked command (Antigravity ends a headless turn on the first denied command). A second failure stops the run.

## Live-tested

Each agent has run live in both roles on a scratch repo: Claude→Codex, Antigravity→Claude and Codex→Antigravity. A fix round (findings → fixes → the critic checking the fixes), an extra round requested after approval, and resuming a failed review also ran live.

## Tests

```bash
python3 -m unittest discover -s tests -t .
```

The tests run the real orchestrator and git against throwaway repositories, using scripted fake agents. They cover every stop condition and guardrail, plus the adapters' command lines and output parsing.
