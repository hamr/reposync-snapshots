#!/usr/bin/env python3
#
# reposync-snapshot -- dated, hardlink-deduplicated snapshots of an RPM repository.
#
# Entry point only.  The package sits beside this file, so running this script puts
# its directory on sys.path and the import resolves without any path juggling.
#
# Requires GNU coreutils (cp -al, du -sb), dnf (with the reposync plugin) and
# createrepo_c.  Python 3.9+.

import sys

from reposync_snapshot.cli import main

if __name__ == "__main__":
    sys.exit(main())
