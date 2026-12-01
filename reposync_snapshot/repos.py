"""Scanning dnf's repos.d for ambiguous repo ids, and reading dnf.conf.

dnf reads only *.repo from reposdir.  If two files define the same [id], dnf resolves
the conflict silently and which baseurl you actually mirrored becomes a guess -- so
the snapshot's provenance is worthless.  Refuse to run until it is resolved.
"""

import re
import subprocess
from pathlib import Path
from typing import NamedTuple, Optional, Sequence

# [[:space:]] in the original; \s matches the same set on a line with no newline left.
_HEADER = re.compile(r"^\s*\[([^\]]+)\]")
_COMMENT = re.compile(r"^\s*[#;]")


class Occurrence(NamedTuple):
    path: str          # relative to ROOT when it lives under it
    line: int          # 1-based


class DuplicateRepoIds(Exception):
    """One or more repo ids are defined more than once."""

    def __init__(self, duplicates: list[tuple[str, list[Occurrence]]]):
        super().__init__("repo id defined more than once")
        self.duplicates = duplicates

    def render(self) -> str:
        """Two-space indent for the id, four for each location -- as the shell had it."""
        out = []
        for repo_id, places in self.duplicates:
            out.append(f"  {repo_id}\n")
            for place in places:
                out.append(f"    {place.path}:{place.line}\n")
        return "".join(out)


def repo_files(reposdirs: Sequence[Path]) -> list[Path]:
    """Every *.repo across all configured directories.

    A list, because dnf's reposdir is one: several directories, searched in
    order.  Treating it as a single path was another way to end up scanning
    somewhere dnf never reads.
    """
    found: list[Path] = []
    for directory in reposdirs:
        found.extend(sorted(Path(directory).glob("*.repo")))
    return found


def _relative(path: Path, root: Path) -> str:
    prefix = str(root).rstrip("/") + "/"
    text = str(path)
    return text[len(prefix):] if text.startswith(prefix) else text


def scan_repo_ids(reposdirs: Sequence[Path], root: Path) -> dict[str, list[Occurrence]]:
    """Every [section] header across *.repo, in first-seen order.

    Commented-out headers and [main] are ignored, and a trailing carriage return is
    stripped so CRLF files parse the same as LF ones.
    """
    found: dict[str, list[Occurrence]] = {}
    for path in repo_files(reposdirs):
        _scan_file(path, root, found)
    return found


def _scan_file(path: Path, root: Path, found: dict[str, list[Occurrence]]) -> None:
    """Add one file's [section] headers to `found`, in first-seen order."""
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return
    for number, raw in enumerate(text.split("\n"), start=1):
        line = raw[:-1] if raw.endswith("\r") else raw
        if _COMMENT.match(line):
            continue
        match = _HEADER.match(line)
        if not match:
            continue
        repo_id = match.group(1)
        if repo_id == "main":
            continue
        found.setdefault(repo_id, []).append(Occurrence(_relative(path, root), number))


def known_repo_ids(reposdirs: Sequence[Path], root: Path, conf: Path) -> set[str]:
    """Every repo id dnf could resolve: repos.d, plus dnf.conf itself.

    A repository may legitimately be defined in the main config rather than in
    repos.d -- which is what the "no *.repo files" warning allows for -- so both
    have to be consulted before deciding an id does not exist.
    """
    found = scan_repo_ids(reposdirs, root)
    _scan_file(Path(conf), root, found)
    return set(found)


def names_are_resolvable(ids: set[str]) -> bool:
    """Whether every section name is literal enough to compare against.

    A section may be written [repo-$releasever], and dnf substitutes from varsdir
    before the id exists.  We do not expand variables, so when any name contains
    one the set cannot be treated as exhaustive and membership proves nothing.
    """
    return not any("$" in name for name in ids)


def check_unique_repoids(reposdirs: Sequence[Path], root: Path, conf: Path) -> Optional[str]:
    """Raise DuplicateRepoIds if any id is defined twice.

    Returns a complete warning string when reposdir holds no *.repo at all -- not an
    error, since the repo may be defined in dnf.conf itself.

    The check is global on purpose: a duplicate among repos you are *not* syncing
    still blocks the run, because the same ambiguity will bite the next person.
    """
    if not repo_files(reposdirs):
        where = ", ".join(str(d) for d in reposdirs)
        return f"no *.repo files in {where}; relying on repos defined in {conf}"

    found = scan_repo_ids(reposdirs, root)
    duplicates = [(rid, places) for rid, places in found.items() if len(places) > 1]
    if duplicates:
        raise DuplicateRepoIds(duplicates)
    return None


def dnf_dump(conf: Path) -> dict[str, str]:
    """dnf's own resolved configuration, as `key = value` pairs.

    Asking dnf rather than parsing dnf.conf ourselves is the only way to get the
    values it will actually use: it applies defaults for keys the file omits --
    reposdir and cachedir both have them -- and expands whatever else it expands.
    Parsing the file gets those cases wrong silently.

    Returns {} if the plugin is missing or the call fails; callers fall back.
    """
    try:
        proc = subprocess.run(
            ["dnf", "-c", str(conf), "config-manager", "--dump"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
    except OSError:
        return {}                   # no dnf at all; the caller falls back
    if proc.returncode != 0:
        return {}
    values: dict[str, str] = {}
    for line in proc.stdout.decode(errors="replace").splitlines():
        key, sep, value = line.partition(" = ")
        if sep and key.strip() and not key.startswith(" "):
            values.setdefault(key.strip(), value.strip())
    return values


def dnf_reposdirs(conf: Path, fallback: Path) -> tuple[list[Path], bool]:
    """Where dnf reads .repo files, and whether we had to guess.

    dnf's value wins; failing that the file is parsed as before; failing that
    the conventional location, which is what the tool used to assume outright.
    """
    raw = dnf_dump(conf).get("reposdir") or _conf_value(conf, "reposdir")
    if not raw:
        return [fallback], True
    parts = [p.strip() for p in raw.replace(",", " ").split()]
    return [Path(p) for p in parts if p], False


def dnf_cachedir(conf: Path) -> Optional[str]:
    """Where dnf caches metadata, asking dnf first and parsing only as a fallback."""
    return dnf_dump(conf).get("cachedir") or _conf_value(conf, "cachedir")


def _conf_value(conf: Path, key: str) -> Optional[str]:
    """One main-section key straight out of the file.  Last definition wins."""
    try:
        text = Path(conf).read_text(errors="replace")
    except OSError:
        return None
    value = None
    for raw in text.split("\n"):
        line = raw[:-1] if raw.endswith("\r") else raw
        stripped = line.strip()
        name, sep, val = stripped.partition("=")
        if sep and name.strip() == key:
            value = val.strip()            # last one wins, as the shell's tail -1 did
    return value or None
