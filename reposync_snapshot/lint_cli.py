"""Argument parsing and the run function for reposync-lint.

Mirrors the other entry points: usage emitted verbatim, argparse parses only,
usage errors exit 1.  Unlike them this needs no dnf config, no repos.d and no
group membership -- any of those can be the thing that is broken, and requiring
them would stop the lint reporting exactly when it is wanted.
"""

import argparse
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import NoReturn, Optional

from . import EX_OK, EX_PROBLEMS, EX_USAGE
from .lint import deep_findings, render
from .settings import ConfigError
from .settings import load as settings_load
from .snapshot import is_snap_id


def usage_text(prog: str) -> str:
    return f"""\
Usage: {prog} [options] [REPOID...]

Report problems in a snapshot tree.  With no REPOID, checks every repository
under the snapshot root.

Options:
  -c, --config PATH   this deployment's reposync.conf, or the directory holding
                      it (default: beside this script)
      --snapshot-root DIR
                      where snapshot trees live, overriding the config
  -q, --quiet         print only problems, not the closing summary
  -h, --help          this message

What it looks for:
  incomplete snapshots, and the disk they hold -- these are never used as a
  seed, but a prune will not remove them, so retention can appear to work and
  silently not; a 'latest' that is missing, dangling, or pointing at a snapshot
  that is not complete; snapshots whose tree no longer matches the rpms.list
  their own run recorded; missing repodata/; leftovers from an interrupted run;
  and anything not owned by the group or not group-writable.

This changes nothing.  Every finding is either something kept deliberately -- a
failed snapshot is evidence -- or wants a decision, so it reports and stops.

Needs no dnf configuration and no credentials.

Exit status:
  0  no problems found
  {EX_USAGE}  usage error
  {EX_PROBLEMS}  problems found
"""


@dataclass
class LintOptions:
    repoids: list[str] = field(default_factory=list)
    config: Optional[str] = None
    snapshot_root: Optional[str] = None
    quiet: bool = False


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        sys.stderr.write(usage_text(self.prog))
        sys.stderr.write(f"{self.prog}: {message}\n")
        raise SystemExit(EX_USAGE)


def parse_args(argv: list[str], prog: str) -> LintOptions:
    parser = _Parser(prog=prog, add_help=False)
    parser.add_argument("-c", "--config", dest="config", metavar="PATH")
    parser.add_argument("--snapshot-root", dest="snapshot_root", metavar="DIR")
    parser.add_argument("-q", "--quiet", action="store_true")
    parser.add_argument("-h", "--help", action="store_true", dest="want_help")
    parser.add_argument("positionals", nargs="*")
    ns, extra = parser.parse_known_args(argv)

    if extra:
        sys.stderr.write(usage_text(prog))
        sys.stderr.write(f"{prog}: unknown option: {extra[0]}\n")
        raise SystemExit(EX_USAGE)
    if ns.want_help:
        sys.stdout.write(usage_text(prog))
        raise SystemExit(EX_OK)

    for repoid in ns.positionals:
        if repoid == "" or any(
            not (c.isascii() and (c.isalnum() or c in "._-")) for c in repoid
        ):
            sys.stderr.write(f"{prog}: invalid repo id: {repoid}\n")
            raise SystemExit(EX_USAGE)

    return LintOptions(
        repoids=list(ns.positionals),
        config=ns.config,
        snapshot_root=ns.snapshot_root,
        quiet=ns.quiet,
    )


def discover(snaproot: Path) -> list[str]:
    """Every repository under the snapshot root, by directory name.

    A repository is any directory holding at least one snapshot id, which keeps
    strays out of the report without needing to be told what they are.
    """
    found = []
    try:
        entries = sorted(os.scandir(snaproot), key=lambda e: e.name)
    except OSError:
        return []
    for entry in entries:
        if not entry.is_dir(follow_symlinks=False):
            continue
        if any(is_snap_id(child.name) for child in os.scandir(entry.path)):
            found.append(entry.name)
    return found


def main(argv: Optional[list[str]] = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    prog = os.path.basename(sys.argv[0])
    opts = parse_args(argv, prog)

    try:
        site = settings_load(
            opts.config, opts.snapshot_root,
            script_dir=Path(os.path.dirname(sys.argv[0]) or "."),
        )
    except ConfigError as exc:
        sys.stderr.write(f"{prog}: {exc}\n")
        return EX_USAGE
    snaproot = site.snaproot

    if not snaproot.is_dir():
        sys.stderr.write(f"{prog}: snapshot root does not exist: {snaproot}\n")
        return EX_USAGE

    repoids = opts.repoids or discover(snaproot)
    if not repoids:
        if not opts.quiet:
            print(f"no repositories under {snaproot}")
        return EX_OK

    findings = []
    for repoid in repoids:
        repodir = snaproot / repoid
        if not repodir.is_dir():
            sys.stderr.write(f"{prog}: no such repository: {repodir}\n")
            return EX_USAGE
        findings.extend(deep_findings(repodir, repoid))

    sys.stdout.write(render(findings, repoids, opts.quiet))
    return EX_PROBLEMS if findings else EX_OK
