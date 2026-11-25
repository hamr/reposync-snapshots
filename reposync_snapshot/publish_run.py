"""Wiring between publish_cli and publish: path resolution, output, error handling.

The same split as cli.py/run.py -- parsing in one place, the flow in another, and
this in between so neither has to know about the other's conventions.
"""

import os
import sys
from pathlib import Path

from . import EX_FS, EX_NEXUS, EX_USAGE
from .nexus import NexusError
from .publish import PublishError, group_name_for, publish, repo_name_for
from .publish_cli import PublishOptions
from .snapshot import Snapshot, abspath, is_snap_id


def run(opts: PublishOptions, prog: str) -> int:
    def say(message: str) -> None:
        if not opts.quiet:
            print(f"{prog}: {message}")

    def warn(message: str) -> None:
        sys.stderr.write(f"{prog}: {message}\n")

    try:
        if not is_snap_id(opts.snapshot_id):
            raise PublishError(EX_USAGE, "--snapshot must look like YYYY-MM-DD.N")

        # Resolved exactly as run.py does, so both entry points agree on where
        # snapshots live even when --root or --snapshot-root is in play.
        if opts.root:
            if not Path(opts.root).is_dir():
                raise PublishError(EX_USAGE, "--root does not exist")
            root = Path(abspath(opts.root))
        else:
            root = Path(abspath(os.path.dirname(sys.argv[0]) or "."))

        snaproot = Path(abspath(opts.snapshot_root or str(root / "snapshots")))
        repodir = snaproot / opts.repoid
        snap = Snapshot(repodir, opts.snapshot_id, opts.repoid)

        # Whether a missing snapshot directory is fatal depends on --promote,
        # which publish() knows about and this does not, so the check lives there.
        repository = opts.repo_name or repo_name_for(opts.repoid, opts.snapshot_id)

        return publish(
            snap=snap,
            repository=repository,
            nexus_url=opts.nexus_url,
            replace=opts.replace,
            group=group_name_for(opts.repoid) if opts.promote else None,
            dry_run=opts.dry_run,
            lockfile=repodir / ".publish.lock",
            say=say,
        )
    except PublishError as exc:
        warn(exc.message)
        return exc.code
    except NexusError as exc:                 # anything the client did not wrap
        warn(str(exc))
        return EX_NEXUS
    except KeyboardInterrupt:
        warn("interrupted")
        return 130
    except Exception as exc:                  # no tracebacks at the user
        warn(f"unexpected error: {exc}")
        return EX_FS
