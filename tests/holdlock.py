#!/usr/bin/env python3
"""Hold a real flock on a file until killed, for tests/smoke.sh.

Replaces the mocked `flock` binary.  The Python implementation calls fcntl.flock
directly, so nothing on PATH can intercept it any more -- and the mock was a no-op
that only ever exercised the error message, never the locking.

    holdlock.py PATH              acquire, print "locked", sleep until killed
    holdlock.py PATH --orphan     acquire, spawn a child holding the inherited fd,
                                  print "locked", and exit immediately

--orphan is the interesting one.  The lock belongs to the open file description, not
to the process, so a dnf child orphaned by SIGKILLing the script keeps it held and a
second run must not join in.  Python defaults to the opposite on both halves
(O_CLOEXEC on open, close_fds on spawn), so this is a regression that would otherwise
be invisible: nothing fails, two runs just write into one snapshot.
"""

import fcntl
import os
import subprocess
import sys
import time


def main() -> int:
    if len(sys.argv) < 2:
        sys.stderr.write("usage: holdlock.py PATH [--orphan]\n")
        return 2
    path = sys.argv[1]
    orphan = "--orphan" in sys.argv[2:]

    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o666)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("busy", flush=True)
        return 1

    if orphan:
        os.set_inheritable(fd, True)
        subprocess.Popen(["sleep", "30"], pass_fds=(fd,))
        print("locked", flush=True)
        return 0                      # we exit; the child keeps the lock

    print("locked", flush=True)
    time.sleep(30)
    return 0


if __name__ == "__main__":
    sys.exit(main())
