"""Thin wrappers around git. The loop never pushes and never touches other branches."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from ai_loop import safefs


class GitError(RuntimeError):
    pass


class UnsafeGitDir(Exception):
    """.git was swapped, or can't be read or restored: running git again could run agent code."""


# Config the loop forces on its own git calls, so nothing an agent wrote can make the loop
# run a command: fsmonitor runs on every status or diff, and hooks on every commit. Hooks
# can live in the working tree (core.hooksPath = .husky), where agents write freely, so the
# loop never runs hooks at all. Your own commits still run them.
SAFE_CONFIG = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null")


def configured_hooks_path(repo: Path) -> Optional[str]:
    """core.hooksPath as you configured it (the loop overrides it for its own calls)."""
    proc = subprocess.run(["git", "config", "--get", "core.hooksPath"], cwd=str(repo), capture_output=True)
    value = proc.stdout.decode("utf-8", errors="replace").strip()
    return value or None


# repo -> (git dir, work tree), fixed when a run starts. Git then never reads `repo/.git`
# again, so an agent can't redirect the loop to a git folder of its own (with its own hooks)
# by rewriting that file, as it could in a linked worktree.
_PINNED: Dict[str, Tuple[str, str]] = {}


def pin(repo: Path) -> None:
    git_dir = os.path.realpath(git(repo, "rev-parse", "--absolute-git-dir").strip())
    _PINNED[str(repo)] = (git_dir, str(repo))


def _run_git(repo: Path, args: Tuple[str, ...]) -> subprocess.CompletedProcess:
    env = None
    if str(repo) in _PINNED:
        git_dir, work_tree = _PINNED[str(repo)]
        env = {**os.environ, "GIT_DIR": git_dir, "GIT_WORK_TREE": work_tree}
    return subprocess.run(["git", *SAFE_CONFIG, *args], cwd=str(repo), capture_output=True, env=env)


def git(repo: Path, *args: str, check: bool = True, keep_newlines: bool = False) -> str:
    proc = _run_git(repo, args)
    # Decode tolerantly: a non-UTF-8 file in a diff must not crash the loop. Never translate
    # line endings: a bare '\r' inside a line must not split it.
    out = proc.stdout.decode("utf-8", errors="replace")
    if check and proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace")
        raise GitError(f"git {' '.join(args)} failed: {err.strip() or out.strip()}")
    return out


def toplevel(path: Path) -> Path:
    return Path(git(path, "rev-parse", "--show-toplevel").strip())


def git_common_dir(repo: Path) -> Path:
    out = Path(git(repo, "rev-parse", "--git-common-dir").strip())
    return out if out.is_absolute() else (repo / out).resolve()


# Files inside .git that make git run commands (hooks, fsmonitor, diff and filter
# drivers, includes) or change what it reads (attributes, excludes).
CONTROL_PATHS = ("config", "config.worktree", "hooks", "info")


@dataclass
class ControlSnapshot:
    tops: List[Tuple[str, str]]  # (base folder, relative path) to watch
    files: Dict[Tuple[str, str], safefs.Entry]
    folders: Dict[str, Tuple[int, int]] = field(default_factory=dict)  # base folder -> (device, inode)


def _folder_id(path: str) -> Optional[Tuple[int, int]]:
    """(device, inode) of a real folder; None if it's missing, a symlink or not a folder."""
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return (info.st_dev, info.st_ino) if stat.S_ISDIR(info.st_mode) else None


def _read_control(tops: List[Tuple[str, str]]) -> Dict[Tuple[str, str], safefs.Entry]:
    files = {}
    for base, rel in tops:
        for path, entry in safefs.read_tree(Path(base), rel).items():
            files[(base, path)] = entry
    return files


def control_snapshot(repo: Path) -> ControlSnapshot:
    git_dir = os.path.realpath(git(repo, "rev-parse", "--absolute-git-dir").strip())
    roots = sorted({git_dir, os.path.realpath(git_common_dir(repo))})
    tops = [(root, name) for root in roots for name in CONTROL_PATHS]
    folders = {root: _folder_id(root) for root in roots}
    dotgit = os.path.join(os.path.realpath(repo), ".git")
    if safefs.read_entry(Path(dotgit)) is not None:
        tops.append((os.path.realpath(repo), ".git"))  # a linked worktree's `.git` file names its git dir
    else:
        folders[dotgit] = _folder_id(dotgit)  # a normal repo's .git folder must stay that folder
    try:
        files = _read_control(tops)
    except OSError as exc:
        raise UnsafeGitDir(f"can't read git's own files before the agent runs: {exc}") from None
    return ControlSnapshot(tops, files, folders)


def restore_control(snapshot: ControlSnapshot) -> Tuple[List[str], List[str]]:
    """Put .git's config, hooks and info files back as they were. Runs no git command and never
    follows a symlink. Returns (paths that had changed, paths that could not be restored safely).
    """
    # .git (and the git dir) must still be the same real folders: if one was swapped for a
    # symlink, restoring "into" it would write wherever it points.
    for folder, identity in snapshot.folders.items():
        if identity is None or _folder_id(folder) != identity:
            raise UnsafeGitDir(f"{folder} was replaced (by a symlink, a file or another folder)")
    try:
        now = _read_control(snapshot.tops)
    except OSError as exc:
        # An unreadable folder could hide a planted hook.
        raise UnsafeGitDir(f"can't read git's own files: {exc}") from None
    changed = sorted(k for k in set(now) | set(snapshot.files) if now.get(k) != snapshot.files.get(k))
    failed = []
    for base, rel in changed:
        if not safefs.restore(Path(base), rel, snapshot.files.get((base, rel))):
            failed.append(str(Path(base) / rel))
    return [str(Path(base) / rel) for base, rel in changed], failed


def head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD").strip()


def current_branch(repo: Path) -> str:
    """Branch name, or '' when HEAD is detached."""
    return git(repo, "branch", "--show-current").strip()


def branch_exists(repo: Path, name: str) -> bool:
    return git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}", check=False).strip() != ""


def status_porcelain(repo: Path) -> str:
    """Uncommitted changes, including untracked files that aren't ignored."""
    return git(repo, "status", "--porcelain", "--untracked-files=all")


def is_clean(repo: Path) -> bool:
    return status_porcelain(repo).strip() == ""


def create_branch(repo: Path, name: str) -> None:
    git(repo, "switch", "-c", name)


def discard_uncommitted(repo: Path) -> None:
    """Throw away uncommitted changes and untracked (non-ignored) files.

    Only called on the loop's own branch, where every uncommitted change was
    made by an agent or the test command during this iteration.
    """
    git(repo, "reset", "--quiet", "--hard", "HEAD")
    git(repo, "clean", "-ffdq")  # -ff: nested git repos too


@dataclass
class StagedChange:
    files: List[str]
    lines_added: int
    lines_removed: int
    added_lines: List[Tuple[str, str]]
    gitlinks: List[str] = field(default_factory=list)  # nested git repos staged as submodule pointers


def stage_all(repo: Path) -> StagedChange:
    git(repo, "add", "-A")
    # --no-renames: a rename is reported as a deletion plus an addition, so both the old
    # and the new path are checked (a renamed protected file must not slip through).
    files = [f for f in git(repo, "diff", "--cached", "--no-renames", "--no-ext-diff", "--name-only", "-z").split("\0") if f]
    added_lines: List[Tuple[str, str]] = []  # (file, added line)
    current, in_hunk = "", False
    # --text: files git would call binary (a NUL byte, or `-diff`/`binary` in .gitattributes)
    # are counted and scanned line by line like any other. Lines are counted from this diff,
    # not --numstat, which ignores --text and reports binary files as '-'.
    added = removed = 0
    diff = git(repo, "-c", "core.quotePath=false", "diff", "--cached", "--no-renames", "--no-ext-diff", "--no-textconv", "--text", "-U0", "--no-color")
    # Split on '\n' only: str.splitlines() also splits on form feeds, '\r' and Unicode line
    # separators, so content could forge a 'diff --git' header and hide later lines.
    for line in diff.split("\n"):
        if line.startswith("diff --git "):
            current, in_hunk = "", False  # header lines follow until the first hunk
        elif not in_hunk:
            if line.startswith("+++ "):
                current = line[6:] if line.startswith("+++ b/") else line[4:]
            elif line.startswith("@@"):
                in_hunk = True
        elif line.startswith("+"):
            # Inside a hunk every '+' line is content, even one that reads '+++ ...'.
            added_lines.append((current, line[1:]))
            added += 1
        elif line.startswith("-"):
            removed += 1
    # A nested git repo is staged as one submodule pointer (mode 160000): its files would
    # never be checked, scanned or seen by the critic.
    # --raw -z gives ':<old mode> <new mode> <old sha> <new sha> <status>' NUL '<path>' NUL ...
    # (one path each with --no-renames); split on NUL only, as paths may hold ':' or spaces.
    gitlinks = []
    tokens = git(repo, "diff", "--cached", "--no-renames", "--raw", "-z").split("\0")
    for meta, path in zip(tokens[0::2], tokens[1::2]):
        modes = meta.lstrip(":").split(" ")
        if len(modes) >= 2 and modes[1] == "160000":
            gitlinks.append(path)
    return StagedChange(files, added, removed, added_lines, gitlinks)


def refs(repo: Path) -> Dict[str, str]:
    """Every ref (branches, tags, remote-tracking refs, stash) and the object it points to."""
    # Symbolic refs are recorded as 'ref:<target>' so they are restored as symbolic refs.
    out = git(repo, "for-each-ref", "--format=%(refname)%00%(objectname)%00%(symref)")
    result = {}
    for line in out.split("\n"):
        if line:
            name, obj, target = line.split("\0")
            result[name] = f"ref:{target}" if target else obj
    return result


def restore_refs(repo: Path, before: Dict[str, str], after: Dict[str, str], skip: str) -> List[str]:
    """Put every ref except `skip` back to how it was. Returns the refs that had changed."""
    changed = sorted(r for r in set(before) | set(after) if r != skip and before.get(r) != after.get(r))
    # Delete new refs first: 'release/v1' must be gone before 'release' can come back.
    for ref in changed:
        if ref not in before:
            git(repo, "update-ref", "--no-deref", "-d", ref)  # never delete what a symbolic ref points to
    for ref in changed:
        if ref in before:
            if before[ref].startswith("ref:"):
                git(repo, "symbolic-ref", ref, before[ref][4:])
            else:
                git(repo, "update-ref", "--no-deref", ref, before[ref])
    return changed


def index_flags(repo: Path) -> Dict[str, str]:
    """Paths marked skip-worktree ('S') or assume-unchanged (lowercase tag) in the index.

    Either flag makes git ignore edits to a tracked file: `git add -A`, `git status` and the
    critic's diff would all miss them.
    """
    flagged = {}
    for record in git(repo, "ls-files", "-v", "-z").split("\0"):
        if len(record) > 2 and (record[0] == "S" or record[0].islower()):
            flagged[record[2:]] = record[0]
    return flagged


def clear_index_flags(repo: Path, paths: List[str]) -> None:
    if paths:
        # Two calls: given both options at once, git applies only the last one.
        git(repo, "update-index", "--no-skip-worktree", "--", *paths)
        git(repo, "update-index", "--no-assume-unchanged", "--", *paths)


def commit(repo: Path, message: str) -> str:
    git(repo, "commit", "--quiet", "-m", message)
    return head(repo)
