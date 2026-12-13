---
name: codex-review
description: Get a second-opinion code review from OpenAI's Codex CLI by running its built-in `codex review` command, read-only, on the current repository. Use ONLY when the user explicitly asks for a Codex review, e.g. "get a Codex review", "have Codex review this", "ask Codex for a second opinion on my changes". Do not run it on your own initiative after making changes.
---

# Codex review

Runs `codex review`, the Codex CLI's non-interactive code review, on this repository and returns its findings as text. Codex runs in a **read-only sandbox**, so it can read the code and run inspection commands like `git diff`, but can't change files.

## When to use

Use it only when the user explicitly asks for a review from Codex. Don't run it automatically after finishing a change, and don't loop review → fix → review unless the user asks for another round.

## The command

Run this from the repository root, exactly as written apart from `<TARGET>`:

```bash
codex --sandbox read-only review <TARGET>
```

Choose exactly one `<TARGET>`:

| The user wants a review of | `<TARGET>` |
|---|---|
| Uncommitted changes (the default) | `--uncommitted` |
| The current branch against a base branch | `--base main` (or the branch they name) |
| A single commit | `--commit <sha>` |
| A pull request | Check that the PR's branch is checked out, then use `--base <PR base branch>` |
| Something specific, in their words | `'<their instructions>'`, as one single-quoted argument |

Use single quotes for custom instructions, so the shell passes them through literally: backticks, `$` and `"` are safe. If the instructions contain a single quote (`'`), write it as `'\''`. For example, `check the user's input` becomes `'check the user'\''s input'`.

Keep `--sandbox read-only` **before** `review`: Codex rejects it after. Don't combine targets. Don't add `--trust`: it permanently marks the project as trusted. Don't change the sandbox flag. If the user names a model, add `-m <model>` before `review`.

### Before running

- **It takes a while.** A review usually takes 1–10 minutes. Give the command a timeout of at least 15 minutes, tell the user it's running, and don't start a second one.
- **Read the end of the output.** Codex writes progress to stderr and only its final review to stdout. The review is the last block of output. Sandbox warnings on stderr, such as `couldn't create cache file ... Operation not permitted`, are expected and harmless.
- **It needs network access.** Codex calls OpenAI's API. If your own environment sandboxes commands, ask for network access for this one command.
- **It needs the Codex CLI installed and logged in.** If `codex` isn't found, tell the user, and don't install it yourself. If it fails with `Error: Not logged in` (exit code 1), ask the user to run `codex login` (or set `CODEX_API_KEY`), then retry. `codex login status` exits 0 when logged in.

## After the review: triage

Codex prints a short summary, then one comment per finding: a priority (`[P0]` is most severe, then `[P1]`, `[P2]`, `[P3]`), a title, file:line, and an explanation.

1. Show the user a summary of Codex's findings, one line each, with priority and file:line.
2. Check each finding against the code yourself. Codex can be wrong or missing context.
3. Sort them into **confirmed**, **not a real issue** (say why), and **unsure**.
4. Fix confirmed findings only if the user asked for fixes, or after they agree. Leave style nits and issues that existed before the change alone unless asked.
5. If you made fixes, don't re-run the review on your own. Offer to.
