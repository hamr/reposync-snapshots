"""Dated, hardlink-deduplicated snapshots of an RPM repository.

Each run produces snapshots/<repoid>/<YYYY-MM-DD.N>/, hardlink-seeded from the most
recent complete snapshot so that unchanged packages cost no additional disk and are
not re-downloaded.  dnf reposync writes directly into the new snapshot directory;
.meta/status marks whether the result is trustworthy.
"""

import os

__all__ = [
    "EX_OK", "EX_USAGE", "EX_REPOSYNC", "EX_CREATEREPO", "EX_FS", "EX_STATE",
    "EX_NEXUS", "EX_PROBLEMS", "GROUP", "UMASK", "umask_value",
    "DEFAULT_NEXUS_USER", "NEXUS_BLOB_STORE",
]

#-- exit codes ----------------------------------------------------------------
# Shared by both entry points, so a code means the same thing whichever ran.

EX_OK = 0
EX_USAGE = 1
EX_REPOSYNC = 2
EX_CREATEREPO = 3
EX_FS = 4
EX_STATE = 5
EX_NEXUS = 6        # reposync-publish only: the appliance or the transport refused
EX_PROBLEMS = 7     # reposync-lint only: the tree has problems, distinct from a
                    # usage error so a wrapper can tell them apart

#-- Nexus ---------------------------------------------------------------------
# The account is overridable from the environment, since a different operator may
# publish; the blob store is not.  It is a property of the appliance rather than of
# a run, so it is fixed here where it can be seen rather than passed on every
# invocation and silently forgotten once.
#
# Note the blob store only takes effect when a repository is *created*.  An existing
# repository keeps whatever store it was made with.

DEFAULT_NEXUS_USER = "admin"
NEXUS_BLOB_STORE = "nersc-sdr"

#-- ownership defaults --------------------------------------------------------
# Snapshots are managed by a team, not one account, so everything this package
# creates is group-owned by GROUP and group-writable -- otherwise no one but whoever
# ran the first sync could take the next snapshot, prune, or move 'latest'.
#
# Files that already exist are never modified.  Seeded packages are hardlinks sharing
# an inode with the previous snapshot, so chgrp'ing one rewrites an older snapshot
# that is supposed to be immutable.  A mismatch is reported with the commands to fix
# it instead.
#
# Overridable from the environment so the test suite can run as whatever group the
# host actually provides.  An empty value counts as unset, matching the shell's
# ${VAR:=default}.

GROUP = os.environ.get("GROUP") or "csgdev"
UMASK = os.environ.get("UMASK") or "0002"


def umask_value() -> int:
    """UMASK as the octal int os.umask() wants.

    Kept separate from the string because the string is what gets printed by
    --dry-run and recorded in run.env, where "0002" must stay "0002".
    """
    return int(UMASK, 8)
