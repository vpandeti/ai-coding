---
name: claude-review
description: Get a second-opinion code review from Claude Code (Anthropic's CLI) by running its /code-review skill read-only on the current repository. Use ONLY when the user explicitly asks for a Claude review, e.g. "get a Claude review", "have Claude review this", "ask Claude Code for a second opinion on my changes". Do not run it on your own initiative after making changes.
---

# Claude review

Runs Claude Code's `/code-review` skill non-interactively on this repository and returns its findings as text. Claude can only **read** the code: it is limited to read tools and `git` inspection commands, and file-editing tools are denied. Git's `--output` option, which writes a file, is blocked as well.

## When to use

Use it only when the user explicitly asks for a review from Claude or Claude Code. Don't run it automatically after finishing a change, and don't loop review → fix → review unless the user asks for another round.

## The command

Run this from the repository root, exactly as written apart from the two placeholders:

```bash
claude -p "/code-review <LEVEL> <TARGET>" \
  --permission-mode dontAsk \
  --allowedTools "Read,Grep,Glob,Agent,Bash(git diff:*),Bash(git log:*),Bash(git show:*),Bash(git status:*),Bash(git blame:*),Bash(git merge-base:*),Bash(gh pr view:*),Bash(gh pr diff:*)" \
  --disallowedTools "Edit,Write,NotebookEdit,Bash(git *--output*)" \
  --no-session-persistence
```

- `<LEVEL>`: `medium` by default. Use `low` for a quick pass. Use `high` only if the user asks for a thorough review. Never use `max` or `ultra`: those start many reviewers and cost much more.
- `<TARGET>`: leave it out to review uncommitted changes. Otherwise pass what the user names: a PR number (`123`), a branch, or a path.

Don't add tools to `--allowedTools` and don't remove `--disallowedTools`. The review must not change files. `Bash(git *--output*)` matters: without it, `git diff --output=<file>` could overwrite files.

### Before running

- **It takes a while.** A review usually takes 30 seconds to 10 minutes. Give the command a timeout of at least 15 minutes, tell the user it's running, and don't start a second one.
- **It needs network access.** `claude` calls Anthropic's API. In a sandboxed agent (for example, Codex's default sandbox), request escalated permissions or network access for this one command, instead of letting it fail.
- **It needs the `claude` CLI installed and logged in.** If the output says `Failed to authenticate` or `not logged in`, stop and ask the user to run `claude` and `/login`, then retry. If `claude` isn't found, tell the user. Don't install it yourself.

## After the review: triage

Claude prints its findings as text. Each one usually has a file:line, a severity (`important`, `pre_existing` or `nit`) and a failure scenario.

1. Show the user a summary of Claude's findings, one line each.
2. Check each finding against the code yourself. Claude can be wrong or missing context.
3. Sort them into **confirmed**, **not a real issue** (say why), and **unsure**.
4. Fix confirmed findings only if the user asked for fixes, or after they agree. Leave `nit` and `pre_existing` findings alone unless asked.
5. If you made fixes, don't re-run the review on your own. Offer to.
