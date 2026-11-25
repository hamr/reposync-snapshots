"""Snapshot identity, the .meta contract, and the package inventory.

A snapshot ID is YYYY-MM-DD.N.  Sequence numbers are max+1 over what is on disk, so a
pruned or failed number is never reused -- which means same-day numbering can restart
at 0 if every snapshot for that date has been pruned.  That is a documented
limitation, not an accident.
"""

import os
import re
from datetime import datetime
from pathlib import Path
from typing import Iterator, Optional

SNAP_ID_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.\d+$")

STATUS_COMPLETE = "complete"
STATUS_FAILED = "failed"
STATUS_IN_PROGRESS = "in_progress"
STATUS_ABSENT = "absent"


def now_iso() -> str:
    """Local time with offset, matching the shell's `date +%FT%T%:z`."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def is_snap_id(value: str) -> bool:
    return bool(SNAP_ID_RE.match(value))


def _sort_key(snap_id: str) -> tuple[str, int]:
    """Date lexically, sequence numerically -- the shell's `sort -t. -k1,1 -k2,2n`."""
    date, _, seq = snap_id.partition(".")
    return date, int(seq)


def newer_id(a: str, b: str) -> bool:
    """True when A sorts after B."""
    return _sort_key(a) > _sort_key(b)


def logical_cwd() -> str:
    """The shell's $PWD when it is honest, else the physical cwd.

    The shell version builds on $PWD and `cd … && pwd`, both of which are *logical*:
    symlinked ancestors are preserved rather than resolved.  Using os.getcwd() here
    would resolve them and report /private/tmp where the shell reports /tmp -- a
    visible difference in run.env and in error messages.
    """
    pwd = os.environ.get("PWD", "")
    if pwd.startswith("/"):
        try:
            if os.path.samestat(os.stat(pwd), os.stat(".")):
                return pwd
        except OSError:
            pass
    return os.getcwd()


def abspath(path: str) -> str:
    """Absolute, normalised path for a directory that need not exist yet.

    Finds the deepest ancestor that does exist, then re-appends the missing tail, so
    '.' and '..' stay out of the paths recorded in run.env and printed in errors.

    Normalises textually rather than with realpath, because the shell's `cd … && pwd`
    is a logical cd: it collapses '..' without resolving symlinks.
    """
    p = path if path.startswith("/") else os.path.join(logical_cwd(), path)
    p = p.rstrip("/") or "/"

    tail: list[str] = []
    while not os.path.isdir(p):
        p, last = os.path.split(p)
        if not last:
            p = "/"
            break
        tail.insert(0, last)
        if not p:
            p = "/"
            break

    p = os.path.normpath(p)
    return os.path.join(p, *tail) if tail else p


def status_of(path: Path) -> str:
    """complete | failed | in_progress | absent, with all whitespace stripped."""
    f = Path(path) / ".meta" / "status"
    try:
        return "".join(f.read_text().split())
    except OSError:
        return STATUS_ABSENT


def snapshot_ids(repodir: Path) -> list[str]:
    """Every snapshot ID directly under repodir, oldest first.

    Symlinks are skipped so 'latest' is never mistaken for a snapshot, and the name
    must parse as an ID so .lock and stray files are ignored too.
    """
    out = []
    try:
        entries = list(os.scandir(repodir))
    except OSError:
        return []
    for entry in entries:
        if entry.is_symlink() or not entry.is_dir():
            continue
        if is_snap_id(entry.name):
            out.append(entry.name)
    return sorted(out, key=_sort_key)


def next_seq(repodir: Path, date: str) -> int:
    """Next unused sequence for date: max+1, never reusing a pruned number."""
    highest = -1
    for snap_id in snapshot_ids(repodir):
        prefix, _, seq = snap_id.partition(".")
        if prefix == date:
            highest = max(highest, int(seq))
    return highest + 1


def newest_complete(repodir: Path, exclude: Optional[str] = None) -> Optional[str]:
    """The newest complete snapshot, ignoring `exclude` (normally the one being built)."""
    best = None
    for snap_id in snapshot_ids(repodir):      # oldest first, so the last wins
        if snap_id == exclude:
            continue
        if status_of(repodir / snap_id) == STATUS_COMPLETE:
            best = snap_id
    return best


def snapshot_files(root: Path, include_meta: bool = False) -> Iterator[str]:
    """Every regular file under root, as a root-relative path.

    Confined to one filesystem: a snapshot is a plain tree of hardlinks and downloads
    on a single device, so anything mounted inside it is not part of the snapshot.

    .meta/ is excluded by default, because it holds this tool's own bookkeeping
    rather than repository content.  Publishing passes include_meta when asked to
    carry the provenance across too.
    """
    root = Path(root)
    try:
        device = root.stat().st_dev
    except OSError:
        return
    for dirpath, dirnames, filenames in os.walk(root):
        if not include_meta and Path(dirpath) == root:
            dirnames[:] = [d for d in dirnames if d != ".meta"]
        dirnames[:] = [
            d for d in dirnames
            if not os.path.islink(os.path.join(dirpath, d))
            and _same_device(os.path.join(dirpath, d), device)
        ]
        for name in filenames:
            full = os.path.join(dirpath, name)
            if _same_device(full, device):
                yield os.path.relpath(full, root)


def _rpms(root: Path) -> Iterator[str]:
    """Every .rpm under root, as a root-relative path, excluding .meta."""
    return (path for path in snapshot_files(root) if path.endswith(".rpm"))


def _same_device(path: str, device: int) -> bool:
    try:
        return os.stat(path).st_dev == device
    except OSError:
        return False


def count_rpms(root: Path) -> int:
    return sum(1 for _ in _rpms(root))


def write_rpm_list(root: Path) -> int:
    """Write .meta/rpms.list and return the count.

    Sorted on bytes.  Note this is not what makes the ordering match the shell's
    `LC_ALL=C sort`: Python's sorted() is codepoint-ordered and UTF-8 preserves
    codepoint order, so plain sorted() already agrees for any decodable name.  The
    locale-aware collation LC_ALL=C exists to defeat is a sort(1) concern that never
    applied here.  fsencode is kept only because it is also right for names holding
    undecodable bytes, which surrogateescape would otherwise order oddly.
    """
    root = Path(root)
    paths = sorted(_rpms(root), key=os.fsencode)
    (root / ".meta" / "rpms.list").write_text("".join(p + "\n" for p in paths))
    return len(paths)


def integrity_problems(snap: "Snapshot") -> Optional[str]:
    """How the tree differs from the inventory the run recorded, or None.

    Costs a walk and no hashing.  It catches a snapshot that changed after it
    completed -- a seed written through a shared inode, a half-finished prune, a
    stray deletion.

    Returns a description rather than raising, because two callers want different
    things from the same answer: the publisher refuses, the lint reports.  The
    description carries no repo or snapshot prefix, so each can frame it.
    """
    recorded = snap.meta / "rpms.list"
    try:
        expected = set(recorded.read_text().splitlines())
    except OSError:
        return "has no .meta/rpms.list to check against"

    present = {p for p in _rpms(snap.path)}
    missing = sorted(expected - present)
    extra = sorted(present - expected)
    if not (missing or extra):
        return None

    detail = []
    if missing:
        detail.append(f"{len(missing)} missing (e.g. {missing[0]})")
    if extra:
        detail.append(f"{len(extra)} unexpected (e.g. {extra[0]})")
    return "no longer matches its own rpms.list: " + ", ".join(detail)


class Snapshot:
    """One snapshot directory and its .meta contract."""

    def __init__(self, repodir: Path, snap_id: str, repoid: str):
        self.repodir = Path(repodir)
        self.snap_id = snap_id
        self.repoid = repoid

    @property
    def path(self) -> Path:
        return self.repodir / self.snap_id

    @property
    def meta(self) -> Path:
        return self.path / ".meta"

    @property
    def run_env(self) -> Path:
        return self.meta / "run.env"

    def status(self) -> str:
        return status_of(self.path)

    def set_status(self, value: str) -> None:
        (self.meta / "status").write_text(value + "\n")

    def env_get(self, key: str) -> str:
        """Last value wins -- run.env is an append-only journal."""
        try:
            lines = self.run_env.read_text().splitlines()
        except OSError:
            return ""
        prefix = key + "="
        found = ""
        for line in lines:
            if line.startswith(prefix):
                found = line[len(prefix):]
        return found

    def env_put(self, key: str, value: object) -> None:
        """Append KEY=VALUE.  Newlines collapse to spaces so one key stays one line."""
        text = str(value).replace("\n", " ")
        with self.run_env.open("a") as fh:
            fh.write(f"{key}={text}\n")
