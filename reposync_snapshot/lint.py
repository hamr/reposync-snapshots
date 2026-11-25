"""Finding problems in a snapshot tree that nothing else reports.

The one that prompted this: a SIGKILLed sync leaves status=in_progress, and
because that snapshot hardlinks its seed's packages, a later --keep prune frees
nothing.  Retention looks like it worked and did not.  An incomplete snapshot is
never *used* -- newest_complete only returns complete ones and --seed refuses
anything else -- so the damage is held disk and invisibility, not contamination.

Checks come in two costs, and the split is the point.  The cheap ones are a status
read per snapshot and one directory scan, so the sync runs them on every invocation
and points here.  The dear ones walk whole trees and belong only to the lint.

Nothing here fixes anything.  Every finding is either a deliberate keep -- a failed
snapshot is evidence -- or wants a decision, so this says what is wrong and stops,
the same posture as the ownership and blob store checks.
"""

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from . import GROUP, external
from .ownership import OwnershipError, check_ownership
from .snapshot import (
    STATUS_COMPLETE,
    Snapshot,
    integrity_problems,
    is_snap_id,
    snapshot_ids,
    status_of,
)
from .verify import MUTATED_LIST, SEED_STATE


@dataclass
class Finding:
    """One problem, attributed to the thing it is about."""

    repoid: str
    subject: str        # a snapshot id, 'latest', or a stray filename
    problem: str
    bytes_held: int = 0     # non-zero only where disk is the point


def _held(path: Path) -> int:
    """Apparent size, counting hardlinks once.  0 when du cannot say."""
    try:
        return int(external.disk_usage(path) or 0)
    except ValueError:
        return 0


def human(count: int) -> str:
    size = float(count)
    for unit in ["B", "K", "M", "G", "T"]:
        if size < 1024 or unit == "T":
            return f"{size:.0f}{unit}" if unit == "B" else f"{size:.1f}{unit}"
        size /= 1024
    return f"{size:.1f}T"


#-- cheap: a status read per snapshot, and one scan of the repo directory --------


def cheap_findings(repodir: Path, repoid: str, skip: Optional[str] = None) -> list[Finding]:
    """Problems visible without walking any snapshot.

    `skip` excludes the snapshot a run is currently building, or every --retry
    would report the thing it is fixing.
    """
    repodir = Path(repodir)
    found: list[Finding] = []
    ids = snapshot_ids(repodir)

    for snap_id in ids:
        if snap_id == skip:
            continue
        state = status_of(repodir / snap_id)
        if state != STATUS_COMPLETE:
            found.append(Finding(repoid, snap_id, state))

    found.extend(_latest_findings(repodir, repoid, ids))
    found.extend(_stray_findings(repodir, repoid))
    return found


def _latest_findings(repodir: Path, repoid: str, ids: list[str]) -> list[Finding]:
    latest = repodir / "latest"
    if not latest.is_symlink():
        if ids and not latest.exists():
            return [Finding(repoid, "latest", "missing, though snapshots exist")]
        return []

    target = os.readlink(latest)
    if not (repodir / target).is_dir():
        return [Finding(repoid, "latest", f"dangles: {target} does not exist")]
    state = status_of(repodir / target)
    if state != STATUS_COMPLETE:
        return [Finding(repoid, "latest", f"points at {target}, which is {state}")]
    return []


def _stray_findings(repodir: Path, repoid: str) -> list[Finding]:
    """Files a killed run can leave in the repo directory."""
    found = []
    try:
        entries = sorted(os.scandir(repodir), key=lambda e: e.name)
    except OSError:
        return []
    for entry in entries:
        if entry.name.startswith(".linkprobe."):
            found.append(Finding(repoid, entry.name, "left by an interrupted run"))
        elif entry.name == ".latest.tmp":
            found.append(
                Finding(repoid, entry.name,
                        "left by a run that died while moving 'latest'")
            )
        elif (entry.is_dir(follow_symlinks=False) and not is_snap_id(entry.name)
                and not entry.name.startswith(".")):
            found.append(Finding(repoid, entry.name,
                                 "unexpected directory, not a snapshot id"))
    return found


#-- dear: whole-tree walks, for the lint only ------------------------------------


def deep_findings(repodir: Path, repoid: str) -> list[Finding]:
    """Everything cheap_findings reports, plus what needs the tree walked."""
    repodir = Path(repodir)
    found = cheap_findings(repodir, repoid)

    # Attribute held disk to the incomplete snapshots, since that is the number
    # that makes a prune look like it worked when it did not.
    for finding in found:
        if is_snap_id(finding.subject) and finding.problem != STATUS_COMPLETE:
            finding.bytes_held = _held(repodir / finding.subject)

    try:
        check_ownership(repodir, f"repo directory {repoid}", 0)
    except OwnershipError as exc:
        found.append(Finding(repoid, ".", _ownership_problem(exc, repodir)))

    for snap_id in snapshot_ids(repodir):
        found.extend(_snapshot_findings(repodir, repoid, snap_id))
    return found


def _snapshot_findings(repodir: Path, repoid: str, snap_id: str) -> list[Finding]:
    found = []
    snap = Snapshot(repodir, snap_id, repoid)
    complete = status_of(snap.path) == STATUS_COMPLETE

    if complete:
        problem = integrity_problems(snap)
        if problem:
            found.append(Finding(repoid, snap_id, problem))
        if not (snap.path / "repodata").is_dir():
            found.append(Finding(repoid, snap_id,
                                 "has no repodata/; dnf cannot use it"))

    if (snap.meta / SEED_STATE).exists():
        found.append(Finding(repoid, snap_id,
                             f"has a leftover .meta/{SEED_STATE}; a run died "
                             f"between recording and checking"))
    if (snap.meta / MUTATED_LIST).exists():
        found.append(Finding(repoid, snap_id,
                             f"has .meta/{MUTATED_LIST}; a later run found this "
                             f"snapshot written through"))

    try:
        check_ownership(snap.path, snap_id)
    except OwnershipError as exc:
        found.append(Finding(repoid, snap_id, _ownership_problem(exc, snap.path)))
    return found


def _ownership_problem(exc: OwnershipError, base: Path) -> str:
    """The ownership complaint without the subject, which is already the column.

    The offending path is shown relative to the thing being reported on, so a
    finding reads "not group-writable: .meta/status" rather than repeating the
    snapshot id and then an absolute path.
    """
    fault = "not in group" if "not in group" in exc.lines[0] else "not group-writable"
    if exc.offender is None:
        return fault
    try:
        where = exc.offender.relative_to(base)
    except ValueError:
        return f"{fault}: {exc.offender}"
    return fault if str(where) == "." else f"{fault}: {where}"


#-- reporting --------------------------------------------------------------------


def render(findings: list[Finding], repoids: list[str], quiet: bool = False) -> str:
    """Group by repository, widest subject first so the columns line up."""
    out: list[str] = []
    by_repo: dict[str, list[Finding]] = {}
    for finding in findings:
        by_repo.setdefault(finding.repoid, []).append(finding)

    for repoid in repoids:
        mine = by_repo.get(repoid, [])
        if not mine:
            continue
        out.append(f"{repoid}\n")
        mine.sort(key=lambda f: (not is_snap_id(f.subject), f.subject))
        width = max(len(f.subject) for f in mine)
        for finding in mine:
            held = f", holding {human(finding.bytes_held)}" if finding.bytes_held else ""
            out.append(f"  {finding.subject.ljust(width)}  {finding.problem}{held}\n")
        out.append("\n")

    if quiet and not findings:
        return ""

    clean = len(repoids) - len(by_repo)
    total_held = sum(f.bytes_held for f in findings)
    summary = f"{len(repoids)} repositor{'y' if len(repoids) == 1 else 'ies'} checked"
    summary += f", {clean} clean" if clean else ""
    if total_held:
        summary += f".  {human(total_held)} held by incomplete snapshots"
    out.append(summary.rstrip() + ".\n")

    if findings:
        out.append(_remediation())
    return "".join(out)


def _remediation() -> str:
    return f"""
Nothing here has been changed.  What to do about each:

  an incomplete snapshot        it is never used as a seed, but it holds disk and
                                a prune will not remove it.  Delete the directory
                                when you no longer want the evidence.
  'latest' dangling or stale    re-run a sync, which moves it on success, or point
                                it at a complete snapshot by hand.
  no longer matches rpms.list   the tree changed after it completed.  Treat the
                                snapshot as untrustworthy and discard it.
  seed-mutated.list present     a later run wrote through this snapshot's inodes.
                                Its contents are not what it recorded.
  a leftover .seedstate         harmless; delete it.
  wrong group or mode           see the chgrp/chmod remediation reposync-snapshot
                                prints when it refuses to seed.
"""
