"""Dated, hardlink-deduplicated snapshots of an RPM repository.

Each run produces snapshots/<repoid>/<YYYY-MM-DD.N>/, hardlink-seeded from the most
recent complete snapshot so that unchanged packages cost no additional disk and are
not re-downloaded.  dnf reposync writes directly into the new snapshot directory;
.meta/status marks whether the result is trustworthy.
"""

__all__ = [
    "EX_OK", "EX_USAGE", "EX_REPOSYNC", "EX_CREATEREPO", "EX_FS", "EX_STATE",
    "EX_NEXUS", "EX_PROBLEMS",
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
