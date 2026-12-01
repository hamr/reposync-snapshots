"""Argument parsing for reposync-publish.

Mirrors cli.py: the usage text is emitted verbatim rather than generated, argparse
parses only, and usage errors exit 1 rather than argparse's 2.  Keeping the two
entry points shaped alike matters more than saving the duplication.
"""

import argparse
import os
import sys
from dataclasses import dataclass
from typing import NoReturn, Optional

from . import EX_FS, EX_NEXUS, EX_OK, EX_STATE, EX_USAGE


def usage_text(prog: str) -> str:
    return f"""\
Usage: {prog} [options] REPOID

Publish one complete snapshot to a Nexus raw repository, one repository per
snapshot, named REPOID-SNAPSHOT by default and created in the nersc-sdr blob
store.  Publishing alone does not make a snapshot current; --promote does.

Options:
  -s, --snapshot ID   snapshot to publish (required; there is no default)
      --repo-name NAME
                      Nexus repository to use instead of the derived name
      --nexus-url URL base URL of the appliance; overrides NEXUS_URL
      --promote       point the group at this snapshot once it is published.
                      The group is named after the repo without the snapshot id,
                      so clients keep one baseurl and it resolves elsewhere.
                      Promoting an older snapshot that is already published
                      uploads nothing and rolls back -- including one --keep has
                      pruned locally, since promotion needs nothing on disk.
      --replace       re-upload every file, deleting any that is already there.
                      For a repository left doubtful by an interrupted publish;
                      an ordinary re-run only uploads what is missing.
  -c, --config PATH   this deployment's reposync.conf, or the directory holding
                      it (default: beside this script)
      --snapshot-root DIR
                      where snapshot trees live, overriding the config
  -n, --dry-run       report what would be created and uploaded; change nothing
  -q, --quiet         only report problems
  -h, --help          this message

Credentials:
  Read from the environment, never from a file under ROOT -- that tree is
  group-writable by design, and the ownership remediation would widen a secret
  left in it.

    NEXUS_URL    base URL of the appliance     (required, or --nexus-url)
    NEXUS_TOKEN  token for that account        (required)
    NEXUS_USER   account name                  (default: admin)

  The token has no command-line equivalent on purpose: arguments are visible
  to anyone who can run ps.

  Both are checked before anything else, so a missing token fails immediately
  rather than after the snapshot has been walked twice.

  The account needs write on the repository contents to upload, and create on
  raw hosted repositories, since every publish makes one.  A repository is
  never deleted; an asset is deleted only by --replace, which therefore also
  wants delete on the repository contents.

The nersc-sdr blob store must already exist; this does not create one, and
says how if it is missing.

The whole snapshot is published, .meta/ included, so the Nexus copy is
byte-identical to the local one and carries upstream's signed metadata with it.

Re-running is safe: what has already been uploaded is asked of Nexus rather than
recorded here, so an interrupted publish resumes and a finished one is a no-op.
That trusts what is already there to be correct, which is the usual case.  Use
--replace when it might not be -- it replaces every file rather than skipping.

Exit status:
  0  success, including "already published, nothing to do"
  {EX_USAGE}  usage or preflight error
  {EX_FS}  filesystem error, including a snapshot that no longer matches rpms.list
  {EX_STATE}  snapshot is not complete, so cannot be published
  {EX_NEXUS}  Nexus refused, or could not be reached
"""


@dataclass
class PublishOptions:
    repoid: str = ""
    snapshot_id: str = ""
    repo_name: Optional[str] = None
    nexus_url: Optional[str] = None
    replace: bool = False
    promote: bool = False
    config: Optional[str] = None
    snapshot_root: Optional[str] = None
    dry_run: bool = False
    quiet: bool = False


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        sys.stderr.write(usage_text(self.prog))
        sys.stderr.write(f"{self.prog}: {message}\n")
        raise SystemExit(EX_USAGE)


def _build_parser(prog: str) -> _Parser:
    p = _Parser(prog=prog, add_help=False)
    p.add_argument("-s", "--snapshot", dest="snapshot_id", metavar="ID")
    p.add_argument("--repo-name", dest="repo_name", metavar="NAME")
    p.add_argument("--nexus-url", dest="nexus_url", metavar="URL")
    p.add_argument("--replace", action="store_true")
    p.add_argument("--promote", action="store_true")
    p.add_argument("-c", "--config", dest="config", metavar="PATH")
    p.add_argument("--snapshot-root", dest="snapshot_root", metavar="DIR")
    p.add_argument("-n", "--dry-run", dest="dry_run", action="store_true")
    p.add_argument("-q", "--quiet", action="store_true")
    p.add_argument("-h", "--help", action="store_true", dest="want_help")
    p.add_argument("positionals", nargs="*")
    return p


def die(prog: str, code: int, message: str) -> NoReturn:
    sys.stderr.write(f"{prog}: {message}\n")
    raise SystemExit(code)


def parse_args(argv: list[str], prog: str) -> PublishOptions:
    parser = _build_parser(prog)
    ns, extra = parser.parse_known_args(argv)
    if extra:
        sys.stderr.write(usage_text(prog))
        die(prog, EX_USAGE, f"unknown option: {extra[0]}")

    if ns.want_help:
        sys.stdout.write(usage_text(prog))
        raise SystemExit(EX_OK)

    if not ns.positionals:
        sys.stderr.write(usage_text(prog))
        raise SystemExit(EX_USAGE)

    repoid, *rest = ns.positionals
    if rest:
        die(prog, EX_USAGE, f"takes exactly one REPOID (got extra: {' '.join(rest)})")
    if not _valid_repoid(repoid):
        die(prog, EX_USAGE, f"invalid repo id: {repoid}")

    # Required rather than defaulted: only selected snapshots are published, so an
    # accidental publish is the failure worth preventing.
    if not ns.snapshot_id:
        die(prog, EX_USAGE, "--snapshot is required; name the snapshot to publish")

    return PublishOptions(
        repoid=repoid,
        snapshot_id=ns.snapshot_id,
        repo_name=ns.repo_name,
        nexus_url=ns.nexus_url,
        replace=ns.replace,
        promote=ns.promote,
        config=ns.config,
        snapshot_root=ns.snapshot_root,
        dry_run=ns.dry_run,
        quiet=ns.quiet,
    )


def _valid_repoid(repoid: str) -> bool:
    return repoid != "" and all(
        c.isascii() and (c.isalnum() or c in "._-") for c in repoid
    )


def main(argv: Optional[list[str]] = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    prog = os.path.basename(sys.argv[0])
    opts = parse_args(argv, prog)

    from .publish_run import run

    return run(opts, prog)
