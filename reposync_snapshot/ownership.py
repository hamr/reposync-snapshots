"""Group ownership, setgid directories, and the checks on what already exists.

The package owns what it creates and nothing else.  setgid on the directories is what
makes that sufficient: dnf's downloads and createrepo_c's repodata/ inherit the group
from their parent, so nothing has to be chased afterwards.

Everything here is confined to one filesystem.  A snapshot is a plain tree of
hardlinks and downloads on a single device, so anything mounted inside it is not
ours: not to walk, not to inspect, and certainly not to refuse a sync over.
"""

import errno
import grp
import os
import stat as statmod
from pathlib import Path
from typing import Iterator, Optional

from .settings import settings


class OwnershipError(Exception):
    """Raised instead of exiting, so the checks stay testable.

    `lines` are printed as warnings in order; `help_target`, when set, is the tree
    the remediation commands should name.
    """

    def __init__(self, lines: list[str], help_target: Optional[Path] = None,
                 offender: Optional[Path] = None):
        super().__init__(lines[0] if lines else "")
        self.lines = lines
        self.help_target = help_target
        # The specific path at fault, carried separately so a caller that is
        # already naming the subject -- the lint, in its own column -- can
        # report it without repeating itself.
        self.offender = offender


def group_gid() -> int:
    """GID for settings.group.  Raises KeyError if the host has no such group."""
    return grp.getgrnam(settings.group).gr_gid


def in_group(gid: int) -> bool:
    """Whether we are a member -- a non-root user cannot chgrp to a group they are not in."""
    return gid == os.getgid() or gid in os.getgroups()


def ensure_owned(path: Path) -> None:
    """Create path group-owned by settings.group and setgid, so its contents inherit the group.

    A directory that already exists is left completely alone; reporting that is
    check_ownership's job, not ours.
    """
    path = Path(path)
    if path.is_dir():
        return
    try:
        os.makedirs(path, exist_ok=True)
    except OSError:
        raise OwnershipError([f"cannot create {path}"])
    try:
        os.chown(path, -1, group_gid())
    except (OSError, KeyError):
        raise OwnershipError([f"cannot set group {settings.group} on {path}"])
    try:
        # g+ws, preserving whatever the umask already granted.
        os.chmod(path, os.stat(path).st_mode | statmod.S_IWGRP | statmod.S_ISGID)
    except OSError:
        raise OwnershipError([f"cannot set group-write and setgid on {path}"])


def normalise_modes(root: Path) -> int:
    """Make the snapshot just built satisfy the ownership contract itself.

    Returns how many entries had to change.

    Modes are inherited rather than enforced: `cp -al` is `--archive --link`, so it
    preserves the seed's modes exactly, regardless of umask.  A chain is therefore
    as correct as its head -- and the head is created by dnf, when there is no seed
    to copy from, with mode choices we neither control nor can verify.  umask
    cannot help, since it only clears bits; a directory created 0755 stays 0755.

    Directories get g+ws.  They are never shared between snapshots -- cp -al makes
    real ones -- so changing them cannot reach the seed.

    Files get g+w only when `nlink == 1`, which is exactly the set this run
    downloaded.  A seeded file shares its inode with the previous snapshot, so
    changing its mode would change that snapshot too, which is the one thing the
    design forbids throughout.

    The group needs no attention: $SNAP is created setgid, so everything dnf and
    createrepo_c write beneath it inherits the right one.
    """
    changed = 0
    for path, st in walk_xdev(root):
        mode = statmod.S_IMODE(st.st_mode)
        if statmod.S_ISDIR(st.st_mode):
            wanted = mode | statmod.S_IWGRP | statmod.S_ISGID
        elif statmod.S_ISREG(st.st_mode) and st.st_nlink == 1:
            wanted = mode | statmod.S_IWGRP
        else:
            continue                    # symlinks, and anything seeded
        if wanted != mode:
            try:
                os.chmod(path, wanted)
            except OSError:
                continue
            changed += 1
    return changed


def walk_xdev(root: Path, maxdepth: Optional[int] = None) -> Iterator[tuple[Path, os.stat_result]]:
    """Yield (path, lstat) for root and everything under it on root's own filesystem.

    lstat rather than stat, because find's default -P does not follow symlinks.
    Entries are visited in sorted order; find's order is whatever readdir returns,
    but nothing depends on which offender is reported first and determinism makes
    the message reproducible.
    """
    root = Path(root)
    try:
        root_st = os.lstat(root)
    except OSError:
        return
    yield root, root_st
    if maxdepth == 0:
        return

    device = root_st.st_dev
    stack: list[tuple[Path, int]] = [(root, 1)]
    while stack:
        directory, depth = stack.pop()
        try:
            entries = sorted(os.scandir(directory), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if st.st_dev != device:          # a mount inside the tree is not ours
                continue
            path = Path(entry.path)
            yield path, st
            if statmod.S_ISDIR(st.st_mode) and (maxdepth is None or depth < maxdepth):
                stack.append((path, depth + 1))


def check_ownership(directory: Path, what: str, maxdepth: Optional[int] = None) -> None:
    """Raise unless directory is owned by settings.group and group-writable throughout.

    maxdepth=0 checks only the directory node itself.  The recursive form is used
    only on a seed, whose every file is about to become a hardlink in the new
    snapshot and therefore has to be right; $REPODIR is checked at depth 0, where all
    that matters is whether the group can create and prune inside it.

    Note this is cheap to *reject* and expensive to *confirm*: proving a tree is
    uniform means statting all of it.  The shell's -quit had the same property.
    """
    gid = group_gid()

    for path, st in walk_xdev(directory, maxdepth):
        if st.st_gid != gid:
            raise OwnershipError(
                [f"{what} is not in group '{settings.group}': {path}"], Path(directory), path
            )

    for path, st in walk_xdev(directory, maxdepth):
        if not st.st_mode & statmod.S_IWGRP:
            raise OwnershipError(
                [f"{what} is not group-writable: {path}"], Path(directory), path
            )


def check_hardlinkable(directory: Path, repodir: Path) -> None:
    """Raise unless we could actually hardlink out of directory.

    Most distributions set fs.protected_hardlinks=1, which forbids linking to a file
    you neither own nor hold read+write on.  Seeding from a snapshot another operator
    created therefore dies partway through cp -al, with a partial snapshot already on
    disk.  Rather than reimplement the kernel's rule, try it: link one real file.
    """
    victim = None
    for path, st in walk_xdev(directory):
        if statmod.S_ISREG(st.st_mode):
            victim = path
            break
    if victim is None:
        return                              # nothing to link; nothing to prove

    probe = Path(repodir) / f".linkprobe.{os.getpid()}"
    _unlink(probe)
    try:
        os.link(victim, probe)
    except OSError as exc:
        _unlink(probe)
        raise OwnershipError(
            [
                f"cannot hardlink from {directory} (tried: {victim})",
                "seeding would fail partway through, leaving an incomplete snapshot",
                _link_hint(exc),
            ],
            Path(directory),
        )
    _unlink(probe)


def _link_hint(exc: OSError) -> str:
    """Name the actual kernel refusal.  os.link gives an errno; `ln` only gave text."""
    if exc.errno == errno.EPERM:
        return "(EPERM: fs.protected_hardlinks forbids linking to another user's file)"
    if exc.errno == errno.EACCES:
        return "(EACCES: no search or write permission on the path)"
    if exc.errno == errno.EXDEV:
        return "(EXDEV: the seed is on a different filesystem from the snapshot tree)"
    return f"({exc.strerror})"


def ownership_help(target: Path) -> str:
    """How to bring an existing tree into settings.group."""
    return f"""
To bring the tree into group '{settings.group}' (as root, or as its current owner):

    find {target} -xdev -exec chgrp {settings.group} {{}} +
    find {target} -xdev -exec chmod g+w {{}} +
    find {target} -xdev -type d -exec chmod g+s {{}} +

Hardlinked packages share inodes between snapshots, so one recursive pass updates
every snapshot at once.  That is why this is left for you to run deliberately,
rather than done piecemeal during a sync.

-xdev matches what this script checks: anything mounted inside the tree is not
part of the snapshot and is left alone.
"""


def _unlink(path: Path) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
