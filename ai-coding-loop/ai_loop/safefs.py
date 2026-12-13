"""Snapshot and restore files without following symlinks.

The loop runs outside the agents' sandboxes, so it must never write through a path an
agent controls: a symlink planted in place of a file or a folder would turn a restore
into a write anywhere the user can write.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Dict, Optional, Tuple

Entry = Tuple[str, bytes, int]  # (kind 'file', 'link' or 'unreadable', content or link target, mode)


def read_entry(path: Path) -> Optional[Entry]:
    """A file or symlink as it is, without following it. None for anything else."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        return ("link", os.readlink(path).encode(), 0)
    if stat.S_ISREG(info.st_mode):
        try:
            with open(path, "rb") as f:
                return ("file", f.read(), stat.S_IMODE(info.st_mode))
        except OSError:
            # chmod 000 must not crash the guard: record the file as present but unreadable,
            # so a change still shows up (and can't be restored, which stops the run safely).
            return ("unreadable", b"", stat.S_IMODE(info.st_mode))
    return None


def read_tree(base: Path, rel: str) -> Dict[str, Entry]:
    """Every file and symlink at or under base/rel, keyed by path relative to base.

    Symlinked folders are recorded as links, never walked into.
    """
    top = base / rel
    entry = read_entry(top)
    if entry is not None:
        return {rel: entry}
    if not top.is_dir() or top.is_symlink():
        return {}
    found = {}
    def fail(error: OSError) -> None:
        raise error  # an unreadable folder could hide files: never treat it as empty

    for dirpath, dirnames, filenames in os.walk(top, followlinks=False, onerror=fail):
        for name in dirnames + filenames:
            p = Path(dirpath) / name
            e = read_entry(p)
            if e is not None:
                found[str(p.relative_to(base))] = e
    return found


def _real_parent(base: Path, rel: str) -> Optional[Path]:
    """base/rel's folder, creating missing folders, or None if any part of it is not a real folder."""
    current = base
    for name in Path(rel).parts[:-1]:
        current = current / name
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            os.mkdir(current, 0o755)
            continue
        if not stat.S_ISDIR(info.st_mode):  # a symlink, or a file
            return None
    return current


def restore(base: Path, rel: str, entry: Optional[Entry]) -> bool:
    """Put base/rel back to `entry` (None: make it absent) without following any symlink.

    Returns False, and changes nothing more, when that can't be done safely: a folder on the
    way is a symlink or a file, a folder now stands where the file was, or the OS refuses.
    """
    parts = Path(rel).parts
    if Path(rel).is_absolute() or ".." in parts or not parts:
        return False
    try:
        parent = _real_parent(base, rel)
        if parent is None:
            return False
        target = parent / parts[-1]
        try:
            if stat.S_ISDIR(os.lstat(target).st_mode):
                return False
            os.unlink(target)  # removes a symlink itself, never what it points to
        except FileNotFoundError:
            pass
        if entry is None:
            return True
        kind, data, mode = entry
        if kind == "unreadable":
            return False
        if kind == "link":
            os.symlink(data.decode(), target)
            return True
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode or 0o600)
        os.fchmod(fd, mode or 0o600)  # os.open's mode is reduced by the umask
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        return True
    except OSError:
        return False
