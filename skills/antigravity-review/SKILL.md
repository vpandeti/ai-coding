---
name: antigravity-review
description: Get a second-opinion code review from Google's Antigravity CLI (`agy`, Gemini models) by running it non-interactively and read-only on the current repository. Use ONLY when the user explicitly asks for an Antigravity or Gemini review, e.g. "get a Gemini review", "have Antigravity review this", "ask agy for a second opinion on my changes". Do not run it on your own initiative after making changes.
---

# Antigravity review

Runs Google's Antigravity CLI (`agy`) non-interactively on this repository, asks it to review the change, and returns its findings as text. Two layers keep it read-only:

- **Permissions, for this run only.** `--settings` applies them to this run and never saves them. They switch off `auto` mode, set the `request-review` tool permission, and allow only read-only commands: `git diff/log/show/status/blame`, `ls`, `cat`, `head`, `tail`, `wc`, `echo` and `pwd`, optionally chained with `&&` but never with newlines. A deny rule blocks any command containing `--output`, because `git diff/log/show --output=<file>` writes a file. Headless `agy` can't ask for approval, so it denies every file write and every other command.
- **Plan mode.** `--mode plan` tells Antigravity to investigate with read-only tools and not implement anything.

Antigravity has no built-in review command, so the review instructions are part of the command below.

## When to use

Use it only when the user explicitly asks for a review from Antigravity, `agy` or Gemini. Don't run it automatically after finishing a change, and don't loop review → fix → review unless the user asks for another round.

## The command

Run this from the repository root, exactly as written apart from `<TARGET>`:

```bash
agy -p 'You are reviewing code changes in this git repository. Review <TARGET>. Use git (for example git diff, git log, git show) and read the surrounding code to understand the change. You may only run these read-only commands: git diff, git log, git show, git status, git blame, ls, cat, head, tail, wc. Run them one at a time and do not combine them with pipes, redirects or other commands. Look for correctness bugs, security problems, and broken behavior that the change introduces. Do not report style preferences. Verify each issue against the code before reporting it, and drop anything you cannot confirm. Do not modify any files. For each finding, give: severity (important, pre_existing, or nit), file:line, a one-sentence summary, and a concrete failure scenario (inputs or state that lead to wrong output or a crash). Start with a one-sentence overall summary. If you find nothing, say No findings.' \
  --mode plan \
  --settings '{"agentMode":"","toolPermission":"request-review","permissions":{"allow":["command(regex:^(git (diff|log|show|status|blame|ls-files|merge-base|rev-parse)|ls|cat|head|tail|wc|echo|pwd)( [^;&|`$<>()\\n\\r]*)?( && (git (diff|log|show|status|blame|ls-files|merge-base|rev-parse)|ls|cat|head|tail|wc|echo|pwd)( [^;&|`$<>()\\n\\r]*)?)*$)"],"deny":["command(regex:.*--output.*)"]}}' \
  --print-timeout 15m
```

`-p` must come first, directly followed by the prompt. Don't change or remove `--mode plan` or `--settings`. In tests without them, `agy -p` ran in `auto` mode and created files. Never add `--dangerously-skip-permissions`.

Replace `<TARGET>` with exactly one of:

| The user wants a review of | `<TARGET>` |
|---|---|
| Uncommitted changes (the default) | `the uncommitted changes (staged, unstaged and untracked; see git status and git diff HEAD)` |
| The current branch against a base branch | `the changes on the current branch compared with main (git diff main...HEAD)` (use the branch they name) |
| A single commit | `commit <sha> (git show <sha>)` |
| Something specific, in their words | the user's own description of what to review |

The prompt is in single quotes, so the shell passes `<TARGET>` through literally: backticks, `$` and `"` are safe. If the text you put in contains a single quote (`'`), write it as `'\''`. For example, `the user's change` becomes `the user'\''s change`.

If the user names a model, add `--model <slug>` (`agy models` lists them). If they ask for a deeper review, add `--effort high`.

### Before running

- **It takes a while.** A review usually takes 1–10 minutes. Give the command a timeout of at least 16 minutes (`--print-timeout 15m` stops it after 15). Tell the user it's running, and don't start a second one.
- **Read stdout.** Antigravity writes the review to stdout, and progress and diagnostics to stderr.
- **Empty output means a blocked command.** If stdout is empty and stderr says `no output produced — a tool required the "command" permission ... auto-denied`, Antigravity tried a command outside the allowlist, and that ended the run. Retry once. If it happens again, tell the user. Don't widen the allowlist or add `--dangerously-skip-permissions`.
- **It needs network access.** `agy` calls Google's API. If your own environment sandboxes commands, ask for network access for this one command.
- **It needs `agy` installed and signed in.** If `agy` isn't found, tell the user, and don't install it yourself. If the output shows `Authentication required` and a Google sign-in URL, `agy` waits 60 seconds for a sign-in, then fails with `authentication failed or timed out` (exit code 1). Ask the user to run `agy` in a terminal and sign in with Google, then retry. Don't open the URL yourself.

## After the review: triage

1. Show the user a summary of Antigravity's findings, one line each, with severity and file:line.
2. Check each finding against the code yourself. Antigravity can be wrong or missing context.
3. Sort them into **confirmed**, **not a real issue** (say why), and **unsure**.
4. Fix confirmed findings only if the user asked for fixes, or after they agree. Leave `nit` and `pre_existing` findings alone unless asked.
5. If you made fixes, don't re-run the review on your own. Offer to.
