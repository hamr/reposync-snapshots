"""External commands and the per-repo lock.

A program that does a whole job end to end stays a subprocess: cp -al, du -sb, dnf and
createrepo_c.  Everything that was shelling out to stand in for a syscall, or whose
output we parse, is native Python elsewhere in the package.

Commands are always built as argument lists and never go near a shell.  The point of
leaving bash is to lose its quoting and word-splitting hazards; shell=True would hand
them straight back.
"""

import fcntl
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional, Sequence

#-- file descriptors children must inherit ------------------------------------
# Python marks new descriptors O_CLOEXEC, and subprocess closes everything but
# stdio by default.  The lock depends on the opposite behaviour, so every fd
# registered here is explicitly handed to each child.

_inherited_fds: set[int] = set()


def inherit_fd(fd: int) -> None:
    os.set_inheritable(fd, True)
    _inherited_fds.add(fd)


def _pass_fds() -> tuple[int, ...]:
    return tuple(sorted(_inherited_fds))


#-- locking -------------------------------------------------------------------


class LockBusy(Exception):
    """Another run already holds this repo's lock."""


class RepoLock:
    """One lock per repo, so different repos can sync in parallel.

    The lock belongs to the open file description, not to this process, so it
    survives for as long as *any* process holding the inherited descriptor is alive
    -- including a dnf or createrepo_c child orphaned by SIGKILLing us.  That is
    deliberate: such an orphan is still writing into the snapshot directory, and a
    second run must not join it.

    This is the behaviour most at risk in the port.  The shell got descriptor
    inheritance for free; Python defaults to the opposite on both halves (O_CLOEXEC
    on open, close_fds on spawn), and losing it would not fail any obvious test --
    it would just let two runs write to one snapshot after a kill.
    """

    def __init__(self, path: Path):
        self.path = Path(path)
        self.fd: Optional[int] = None

    def acquire(self) -> None:
        # O_WRONLY|O_CREAT|O_TRUNC and mode 0666 mirror the shell's `exec 9>`; the
        # umask set at startup is what actually lands it at 0664.
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o666)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise LockBusy(str(self.path))
        # The sync flow never closes this: the descriptor stays open for the life of
        # the process, and the kernel releases the lock when the last holder exits.
        inherit_fd(fd)
        self.fd = fd

    def release(self) -> None:
        """Drop the lock explicitly.

        The sync flow does not call this -- it wants the descriptor to outlive the
        run and be inherited by children.  Publishing is self-contained and may
        happen more than once in a process, so it releases when done.  flock is
        per open file description, so without this a second acquire in the same
        process blocks on the first.
        """
        if self.fd is None:
            return
        _inherited_fds.discard(self.fd)
        os.close(self.fd)
        self.fd = None

    def __enter__(self) -> "RepoLock":
        self.acquire()
        return self

    def __exit__(self, *exc) -> None:
        self.release()


#-- command construction ------------------------------------------------------


def reposync_cmd(conf: Path, repoid: str, snap: Path, arches: Sequence[str]) -> list[str]:
    cmd = [
        "dnf", "-c", str(conf), "reposync",
        f"--repoid={repoid}",
        "--delete", "--newest-only", "--download-metadata", "--norepopath",
        # Give downloads upstream's mtime rather than the moment they landed, so
        # a package's timestamp says when it was published.  Snapshots are dated
        # by their directory name already; the file dates are better spent
        # carrying something the directory cannot.
        "--remote-time",
        f"--download-path={snap}",
    ]
    cmd += [f"--arch={a}" for a in arches]
    return cmd


def createrepo_cmd(cachedir: Path, snap: Path) -> list[str]:
    return ["createrepo_c", "--cachedir", str(cachedir), "-x", ".meta/*", str(snap)]


def makecache_cmd(conf: Path, repoid: str) -> list[str]:
    return ["dnf", "-c", str(conf), "makecache", f"--repo={repoid}"]


#-- running -------------------------------------------------------------------


def run_tee(cmd: Sequence[str], log: Path, quiet: bool) -> int:
    """Run cmd, merging stderr into stdout, to `log` and (unless quiet) the terminal.

    Returns the command's own exit status.  The shell had to reach for PIPESTATUS[0]
    to avoid reporting tee's status instead; here it is simply the return value.
    """
    _unlink(log)
    if quiet:
        with open(log, "wb") as fh:
            return subprocess.run(
                list(cmd), stdout=fh, stderr=subprocess.STDOUT, pass_fds=_pass_fds()
            ).returncode

    with open(log, "wb") as fh:
        proc = subprocess.Popen(
            list(cmd),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            pass_fds=_pass_fds(),
        )
        assert proc.stdout is not None
        with proc.stdout:
            # read1, not readline: dnf draws progress with carriage returns and no
            # newline, and readline would hold each bar hostage until the line ended.
            # tee passes bytes through as they arrive, so this does too.
            while True:
                chunk = proc.stdout.read1(65536)
                if not chunk:
                    break
                sys.stdout.buffer.write(chunk)
                sys.stdout.buffer.flush()
                fh.write(chunk)
        return proc.wait()


def run_to_log(cmd: Sequence[str], log: Path) -> int:
    """Run cmd with all output to `log`.  Returns its exit status."""
    _unlink(log)
    with open(log, "wb") as fh:
        return subprocess.run(
            list(cmd), stdout=fh, stderr=subprocess.STDOUT, pass_fds=_pass_fds()
        ).returncode


def run_quiet(cmd: Sequence[str]) -> int:
    """Run cmd discarding its output.  Returns its exit status."""
    return subprocess.run(
        list(cmd),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        pass_fds=_pass_fds(),
    ).returncode


def last_lines(text: str, lines: int) -> list[str]:
    """The final `lines` lines of text, splitting only on newline.

    Not str.splitlines(), which also breaks on carriage returns -- `tail -n` does not,
    and dnf and createrepo_c both draw progress with them.  A log ending in a newline
    must not yield a trailing empty line either.
    """
    if text.endswith("\n"):
        text = text[:-1]
    if not text:
        return []
    return text.split("\n")[-lines:]


def tail(path: Path, lines: int) -> str:
    try:
        # newline="" keeps carriage returns intact instead of translating them.
        with open(path, "r", errors="replace", newline="") as fh:
            content = fh.read()
    except OSError:
        return ""
    return "".join(line + "\n" for line in last_lines(content, lines))


#-- filesystem operations that stay external ----------------------------------


def hardlink_tree(src: Path, dest_dir: Path) -> int:
    """`cp -al src dest_dir/` -- recursive hardlink copy.

    Stays a subprocess deliberately: re-deriving cp's handling of symlinks, special
    files and permissions is exactly where a reimplementation would grow bugs.
    """
    return subprocess.run(
        ["cp", "-al", "--", str(src), str(dest_dir) + "/"], pass_fds=_pass_fds()
    ).returncode


def disk_usage(path: Path) -> str:
    """`du -sb path | cut -f1` -- apparent size in bytes, counting hardlinks once."""
    proc = subprocess.run(
        ["du", "-sb", "--", str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        pass_fds=_pass_fds(),
    )
    if proc.returncode != 0:
        return ""
    return proc.stdout.decode(errors="replace").split("\t", 1)[0].strip()


def tool_version(cmd: Sequence[str], merge_stderr: bool = True) -> str:
    """First line of a --version banner, or empty if the tool will not say.

    merge_stderr mirrors which stream the shell kept: `dnf --version 2>/dev/null`
    discarded it, `createrepo_c --version 2>&1` folded it in.
    """
    try:
        proc = subprocess.run(
            list(cmd),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if merge_stderr else subprocess.DEVNULL,
            pass_fds=_pass_fds(),
        )
    except OSError:
        return ""
    first = proc.stdout.decode(errors="replace").splitlines()
    return first[0] if first else ""


def have(cmd: str) -> bool:
    return shutil.which(cmd) is not None


def _unlink(path: Path) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def rmtree(path: Path) -> None:
    """`rm -rf` -- a missing path is not an error."""
    shutil.rmtree(path, ignore_errors=True)
