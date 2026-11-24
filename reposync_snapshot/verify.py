"""Seed verification, and the backstop for what it cannot see.

librepo skips a package whose on-disk copy matches the checksum in current upstream
metadata -- lr_download_packages() logs "already downloaded (checksum matches)" and
never opens it.  But on a *mismatch* it does not unlink first: it falls through to
open_target_file(), which opens the existing path with O_CREAT|O_TRUNC|O_RDWR.  A
seeded package is a hardlink to the previous snapshot, so that rewrite lands on a
shared inode and silently changes an older snapshot still marked complete.

Only two things make a seeded package mismatch:

  upstream republished it under the same name -- prevented by verify_seed, which
  unlinks our link so reposync downloads into a fresh inode.  Both sides of that
  comparison come from metadata, so no package is ever hashed.

  our copy is corrupt -- invisible to metadata, since both sides agree on a checksum
  the bytes do not match.  Caught after the fact by check_seed_mutation.
"""

import gzip
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from . import external
from .ownership import walk_xdev

# Greedy and anchored, applied per line, to match `sed -n 's:.*<revision>\(.*\)</…' |
# head -1` exactly: the first line that matches, and the last occurrence on it.
_REVISION = re.compile(r".*<revision>(.*)</revision>")

SEED_STATE = ".seedstate"
MUTATED_LIST = "seed-mutated.list"


def repomd_revision(path: Path) -> str:
    try:
        text = Path(path).read_text(errors="replace")
    except OSError:
        return ""
    for line in text.split("\n"):
        match = _REVISION.match(line)
        if match:
            return match.group(1)
    return ""


def primary_in(directory: Path) -> Optional[Path]:
    """The primary.xml(.gz) directly inside directory, if there is one."""
    for candidate in sorted(Path(directory).glob("*primary.xml*")):
        if candidate.is_file():
            return candidate
    return None


def dnf_repodata(cachedir: Optional[str], repoid: str) -> Optional[Path]:
    """dnf's cached repodata/ for repoid.

    The cache directory name carries a hash suffix, so it has to be globbed rather
    than constructed.
    """
    if not cachedir:
        return None
    cache = Path(cachedir)
    for candidate in sorted(cache.glob(f"{repoid}-*/repodata")):
        if candidate.is_dir():
            return candidate
    exact = cache / repoid / "repodata"
    return exact if exact.is_dir() else None


def load_primary(path: Path) -> dict[str, tuple[Optional[str], str]]:
    """location -> (checksum type, checksum) for every package in a primary.xml."""
    path = Path(path)
    opener = gzip.open if path.name.endswith(".gz") else open
    packages: dict[str, tuple[Optional[str], str]] = {}
    with opener(path, "rb") as fh:
        for _, element in ET.iterparse(fh, events=("end",)):
            if element.tag.rsplit("}", 1)[-1] != "package":
                continue
            location = ctype = csum = None
            for child in element:
                tag = child.tag.rsplit("}", 1)[-1]
                if tag == "location":
                    location = child.get("href")
                elif tag == "checksum":
                    ctype, csum = child.get("type"), (child.text or "").strip()
            if location and csum:
                packages[location] = (ctype, csum)
            element.clear()
    return packages


@dataclass
class PrimaryDiff:
    changed: list[str] = field(default_factory=list)
    incomparable: int = 0


def primary_diff(seed_primary: Path, current_primary: Path) -> PrimaryDiff:
    """Locations present in both whose checksum changed.

    A package whose checksum *type* changed cannot be compared and is counted rather
    than guessed at: treating those as changed would unlink the whole tree the first
    time upstream moved from sha256 to sha512.
    """
    seed = load_primary(seed_primary)
    current = load_primary(current_primary)

    result = PrimaryDiff()
    for location, (ctype, csum) in seed.items():
        if location not in current:
            continue                      # gone upstream; --delete will drop our link
        ctype2, csum2 = current[location]
        if ctype != ctype2:
            result.incomparable += 1
        elif csum != csum2:
            result.changed.append(location)
    return result


@dataclass
class VerifyResult:
    verified: bool
    republished: int = 0
    reason: Optional[str] = None       # why the comparison could not be made


def verify_seed(
    seed_dir: Path,
    snap_dir: Path,
    seed_id: str,
    repoid: str,
    conf: Path,
    cachedir: Optional[str],
    say: Callable[[str], None],
    warn: Callable[[str], None],
) -> VerifyResult:
    """Break our link to every package upstream republished under a name the seed has.

    Returns verified=False when the comparison could not be made, so the caller can
    say so rather than imply the snapshot was checked.
    """
    seed_meta = Path(seed_dir) / ".meta" / "upstream-repodata"

    if not (seed_meta / "repomd.xml").is_file():
        return VerifyResult(False, reason=f"seed {seed_id} archived no repomd.xml")

    say(f"refreshing metadata for {repoid}")
    if external.run_quiet(external.makecache_cmd(conf, repoid)) != 0:
        return VerifyResult(False, reason=f"could not refresh metadata for {repoid}")

    current_repodata = dnf_repodata(cachedir, repoid)
    if current_repodata is None:
        return VerifyResult(False, reason=f"no cached repodata found for {repoid}")

    # Identical revisions mean byte-identical metadata: nothing can have been
    # republished, so there is nothing to compare.  This is the common case.
    seed_rev = repomd_revision(seed_meta / "repomd.xml")
    if seed_rev and seed_rev == repomd_revision(current_repodata / "repomd.xml"):
        say(f"upstream metadata unchanged since {seed_id}; seed is current")
        return VerifyResult(True)

    seed_primary = primary_in(seed_meta)
    if seed_primary is None:
        return VerifyResult(False, reason=f"seed {seed_id} archived no primary.xml")
    current_primary = primary_in(current_repodata)
    if current_primary is None:
        return VerifyResult(False, reason=f"no primary.xml in {current_repodata}")

    diff = primary_diff(seed_primary, current_primary)
    if diff.incomparable:
        warn(
            f"{diff.incomparable} package(s) changed checksum type upstream "
            f"and were not compared"
        )

    unlinked = 0
    for location in diff.changed:
        target = Path(snap_dir) / location
        if not target.exists():
            continue
        os.unlink(target)
        unlinked += 1

    if unlinked:
        say(f"{unlinked} package(s) republished upstream; unlinked so they download fresh")
    return VerifyResult(True, republished=unlinked)


#-- mutation detection --------------------------------------------------------
# ctime is recorded alongside mtime because it moves on any write even if something
# restored the mtime.  Both are second-granular, so a rewrite that preserves size and
# lands within the same second is invisible here -- prevention is the guarantee, this
# is only the net beneath it.


def record_seed_state(snap_dir: Path) -> None:
    """Note inode, size, mtime and ctime for every hardlinked file in the snapshot."""
    snap_dir = Path(snap_dir)
    lines = []
    for path, st in walk_xdev(snap_dir):
        if st.st_nlink > 1 and os.path.isfile(path):
            lines.append(f"{st.st_ino} {st.st_size} {int(st.st_mtime)} "
                         f"{int(st.st_ctime)} {path}\n")
    (snap_dir / ".meta" / SEED_STATE).write_text("".join(lines))


def check_seed_mutation(snap_dir: Path) -> list[str]:
    """Which recorded files were written through their shared inode.

    An unchanged inode with a moved size or timestamp means the write landed on
    storage the seed still points at.  A *new* inode means reposync did it safely.
    """
    snap_dir = Path(snap_dir)
    state = snap_dir / ".meta" / SEED_STATE
    out = snap_dir / ".meta" / MUTATED_LIST
    try:
        recorded = state.read_text().splitlines()
    except OSError:
        return []

    mutated = []
    for line in recorded:
        parts = line.split(" ", 4)
        if len(parts) != 5:
            continue
        ino, size, mtime, ctime, path = parts
        if not os.path.isfile(path):
            continue                              # --delete dropped our link
        try:
            st = os.stat(path)
        except OSError:
            continue
        if str(st.st_ino) != ino:
            continue                              # new inode: done safely
        if (str(st.st_size), str(int(st.st_mtime)), str(int(st.st_ctime))) == (
            size, mtime, ctime
        ):
            continue
        mutated.append(path)

    state.unlink(missing_ok=True)
    if mutated:
        out.write_text("".join(p + "\n" for p in mutated))
    else:
        out.unlink(missing_ok=True)
    return mutated
