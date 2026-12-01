"""The linear run flow: preflight, lock, claim, seed, sync, publish, prune.

Split out from cli.py, which the plan had holding both.  Parsing plus the verbatim
usage text is already ~200 lines, and this is more again.
"""

import os
import signal
import sys
from pathlib import Path
from typing import Optional

from . import (
    EX_CREATEREPO,
    EX_FS,
    EX_OK,
    EX_REPOSYNC,
    EX_STATE,
    EX_USAGE,
)
from . import external, repos, verify
from .settings import ConfigError
from .settings import load as settings_load
from .settings import settings
from .lint import cheap_findings
from .cli import Options
from .ownership import (
    OwnershipError,
    check_hardlinkable,
    check_ownership,
    ensure_owned,
    group_gid,
    in_group,
    normalise_modes,
    ownership_help,
)
from .report import report_complete, report_failure
from .snapshot import (
    STATUS_ABSENT,
    STATUS_COMPLETE,
    STATUS_FAILED,
    STATUS_IN_PROGRESS,
    Snapshot,
    abspath,
    is_snap_id,
    newest_complete,
    next_seq,
    now_iso,
    snapshot_ids,
    status_of,
    write_rpm_list,
)

REQUIRED_COMMANDS = ["dnf", "createrepo_c", "cp", "du"]

# Characters bash's printf %q leaves unquoted.  Anything else gets a backslash, which
# is what makes the dry run print `-x .meta/\*` rather than shell-quoting the whole
# argument differently from the original.
_SAFE = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_./:=@%+,-")


class Die(Exception):
    """Exit with a code and one message, the way the shell's die() did."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def bash_quote(word: str) -> str:
    if word == "":
        return "''"
    return "".join(c if c in _SAFE else "\\" + c for c in word)


def quoted(argv: list[str]) -> str:
    """Each word followed by a space, as `printf '%q ' "${ARR[@]}"` produced."""
    return "".join(bash_quote(w) + " " for w in argv)


class Runner:
    def __init__(self, opts: Options, prog: str):
        self.opts = opts
        self.prog = prog
        self.stage = "init"
        self.claimed = False
        self.resuming = False
        self.snap: Optional[Snapshot] = None
        self.seed_id: Optional[str] = None

    #-- output ----------------------------------------------------------------

    def say(self, message: str) -> None:
        if not self.opts.quiet:
            print(f"{self.prog}: {message}")

    def warn(self, message: str) -> None:
        sys.stderr.write(f"{self.prog}: {message}\n")

    def set_stage(self, stage: str) -> None:
        """Record progress as we go, so a SIGKILLed run still says where it died."""
        self.stage = stage
        if self.claimed and self.snap:
            self.snap.env_put("stage", stage)

    #-- preflight -------------------------------------------------------------

    def preflight(self) -> None:
        opts = self.opts

        # Everything site-specific resolves here, once: ROOT from -c, the config
        # file inside it, then the snapshot root.  This used to be copy-pasted
        # into all three entry points.
        try:
            site = settings_load(
                opts.config, opts.snapshot_root,
                script_dir=Path(os.path.dirname(sys.argv[0]) or "."),
            )
        except ConfigError as exc:
            raise Die(EX_USAGE, str(exc))
        self.root, self.conf, self.snaproot = site.root, site.conf, site.snaproot
        # -a is repeatable, so an empty list means "unset" and the
        # configured default applies.
        self.arches = opts.arches or site.arches

        # After the config is read, since the umask is one of its settings, but
        # before anything is created, so the lock file, every .meta file and
        # everything dnf and createrepo_c write inherit it.
        os.umask(site.umask_value())

        if not self.conf.is_file():
            raise Die(EX_USAGE, f"dnf config not found: {self.conf}")

        # Ask dnf where it reads .repo files rather than assuming ROOT/dnf/repos.d.
        # dnf applies its own default when the key is absent, and the value is a
        # list, so guessing could leave us scanning somewhere it never looks.
        self.reposdirs, guessed = repos.dnf_reposdirs(
            self.conf, self.root / "dnf" / "repos.d"
        )
        if guessed:
            self.warn(f"dnf did not report reposdir; assuming {self.reposdirs[0]}")

        for command in REQUIRED_COMMANDS:
            if not external.have(command):
                raise Die(EX_USAGE, f"required command not found: {command}")

        # A non-root user cannot chgrp to a group they are not in.  Catch that here
        # rather than after a multi-gigabyte download.
        try:
            gid = group_gid()
        except KeyError:
            raise Die(EX_USAGE, f"group does not exist here: {settings.group}")
        if os.geteuid() != 0 and not in_group(gid):
            import pwd
            user = pwd.getpwuid(os.getuid()).pw_name
            raise Die(EX_USAGE, f"{user} is not a member of group {settings.group}")

        try:
            empty = repos.check_unique_repoids(self.reposdirs, self.root, self.conf)
        except repos.DuplicateRepoIds as exc:
            sys.stderr.write(f"{self.prog}: repo id defined more than once:\n")
            sys.stderr.write(exc.render())
            raise Die(EX_USAGE, "refusing to sync an ambiguous repo id")
        if empty:
            self.warn(empty)

        # Before anything is created.  Without this a typo'd repo id gets a repo
        # directory, a lock and a failed snapshot before dnf is even asked, and
        # the wreckage then shows up in reposync-lint as a phantom repository.
        #
        # Skipped when nothing is defined anywhere, and when any section name
        # carries a $variable we cannot expand -- in both cases membership would
        # prove nothing, and a false refusal is worse than a late failure.
        known = repos.known_repo_ids(self.reposdirs, self.root, self.conf)
        if known and repos.names_are_resolvable(known) and opts.repoid not in known:
            raise Die(
                EX_USAGE,
                f"no such repo id in the dnf configuration: {opts.repoid}\n"
                f"  known: {', '.join(sorted(known))}",
            )

        # Snapshots are bulk data and commonly live on their own volume.  Nothing
        # hardlinks between $ROOT and the snapshot tree -- only between sibling
        # snapshots -- so the two are free to be on different filesystems.
        self.repodir = self.snaproot / opts.repoid
        self.cachedir = self.root / "dnf" / "createrepo-cache"
        self.lockfile = self.repodir / ".lock"

        # An existing repodir is checked at depth 0 only: what matters here is
        # whether the group can create and prune inside it.  Its snapshots are
        # checked individually, and only when one is about to be used as a seed.
        if self.repodir.is_dir():
            check_ownership(self.repodir, f"repo directory {opts.repoid}", 0)

        if not opts.dry_run:
            ensure_owned(self.repodir)
            ensure_owned(self.cachedir)

    #-- lock ------------------------------------------------------------------

    def take_lock(self) -> None:
        """One lock per repo, so separate invocations can sync different repos.

        Taken before the status check, so that reaching the check at all proves no
        live writer owns this repo and an in_progress status therefore means a dead
        run.  Skipped for --dry-run, which must leave no trace.
        """
        if self.opts.dry_run:
            return
        try:
            external.RepoLock(self.lockfile).acquire()
        except external.LockBusy:
            raise Die(
                EX_FS,
                f"another {self.prog} is already syncing {self.opts.repoid} "
                f"(lock: {self.lockfile})",
            )

    #-- snapshot id and existing state ----------------------------------------

    def resolve_snapshot(self) -> str:
        opts = self.opts
        if opts.snapshot_id:
            if not is_snap_id(opts.snapshot_id):
                raise Die(EX_USAGE, "--snapshot must look like YYYY-MM-DD.N")
            snap_id = opts.snapshot_id
        else:
            from datetime import date
            today = date.today().isoformat()
            snap_id = f"{today}.{next_seq(self.repodir, today)}"
        self.snap = Snapshot(self.repodir, snap_id, opts.repoid)
        return snap_id

    def note_problems(self) -> None:
        """Mention anything wrong with this repo's tree, and point at the lint.

        Only the checks that cost nothing -- a status read per snapshot and one
        directory scan.  The expensive ones walk whole trees and belong to
        reposync-lint, which this names rather than doing its work.

        Never blocks the sync: a messy tree is a reason to tell someone, not a
        reason to stop mirroring.  The snapshot this run is building is excluded,
        or every --retry would report the thing it is fixing.
        """
        assert self.snap
        findings = cheap_findings(self.repodir, self.opts.repoid,
                                  skip=self.snap.snap_id)
        if not findings:
            return
        incomplete = sum(1 for f in findings if is_snap_id(f.subject))
        others = len(findings) - incomplete
        parts = []
        if incomplete:
            parts.append(f"{incomplete} incomplete snapshot"
                         f"{'s' if incomplete != 1 else ''}")
        if others:
            parts.append(f"{others} other problem{'s' if others != 1 else ''}")
        self.warn(f"{' and '.join(parts)} in this repo; "
                  f"run 'reposync-lint {self.opts.repoid}' for detail")

    def dispatch_on_status(self) -> str:
        assert self.snap
        opts = self.opts
        state = self.snap.status()
        tag = f"{opts.repoid}/{self.snap.snap_id}"

        if state == STATUS_COMPLETE:
            if opts.do_force:
                self.say(f"--force: discarding complete snapshot {tag}")
            else:
                sys.stdout.write(report_complete(self.snap))
                raise SystemExit(EX_OK)
        elif state in (STATUS_FAILED, STATUS_IN_PROGRESS):
            if opts.do_force:
                self.say(f"--force: discarding {state} snapshot {tag}")
            elif opts.do_retry:
                self.resuming = True
            else:
                sys.stderr.write(report_failure(self.snap, state, self.prog))
                raise SystemExit(EX_STATE)
        elif state == STATUS_ABSENT and opts.do_retry:
            self.warn(f"--retry: {tag} does not exist yet; creating it")
        return state

    def resolve_seed(self, state: str) -> None:
        assert self.snap
        opts = self.opts
        if self.resuming:
            self.seed_id = self.snap.env_get("seed") or None
            self.say(
                f"resuming {state} snapshot {opts.repoid}/{self.snap.snap_id} "
                f"(seeded from {self.seed_id or 'none'})"
            )
        elif not opts.do_seed:
            self.seed_id = None
        elif opts.seed_id:
            if not is_snap_id(opts.seed_id):
                raise Die(EX_USAGE, "--seed must look like YYYY-MM-DD.N")
            if not (self.repodir / opts.seed_id).is_dir():
                raise Die(EX_USAGE, f"seed snapshot not found: {opts.seed_id}")
            if status_of(self.repodir / opts.seed_id) != STATUS_COMPLETE:
                raise Die(EX_USAGE, f"seed snapshot {opts.seed_id} is not complete")
            self.seed_id = opts.seed_id
        else:
            self.seed_id = newest_complete(self.repodir, exclude=self.snap.snap_id)

        # Vet the seed before anything is created, so a refusal leaves no half-built
        # snapshot behind.  Skipped when resuming: --retry re-enters a snapshot that
        # was already seeded, and re-checking would reject a recovery the tree no
        # longer depends on.
        if not self.resuming and self.seed_id:
            seed_path = self.repodir / self.seed_id
            check_ownership(seed_path, f"seed snapshot {self.seed_id}")
            if not opts.dry_run:
                check_hardlinkable(seed_path, self.repodir)

    #-- dry run ---------------------------------------------------------------

    def print_dry_run(self, state: str, dnf_cmd: list[str], createrepo: list[str]) -> None:
        assert self.snap
        opts = self.opts
        if not self.seed_id:
            verify_note = "n/a (no seed)"
        elif opts.do_seed_verify:
            verify_note = f"compare {self.seed_id} metadata against upstream"
        else:
            verify_note = "skipped"

        out = [
            f"root:     {self.root}\n",
            # Named explicitly, including when there isn't one: a value that
            # looks wrong is usually a file that was not where it was thought
            # to be, and "none" answers that in one line.
            f"config:   {settings.config_file or 'none (built-in defaults)'}\n",
            f"snaproot: {self.snaproot}\n",
            f"conf:     {self.conf}\n",
            f"repo:     {opts.repoid}\n",
            f"snapshot: {self.snap.path}  (currently: {state})\n",
            f"seed:     {self.seed_id or 'none (full download)'}\n",
            f"verify:   {verify_note}\n",
            f"group:    {settings.group}\n",
            f"umask:    {settings.umask}\n",
            f"keep:     {opts.keep if opts.keep else 'all'}\n",
            f"reposync:    {quoted(dnf_cmd)}\n",
        ]
        if opts.do_createrepo:
            out.append(f"createrepo:  {quoted(createrepo)}\n")
        else:
            out.append("createrepo:  skipped\n")
        if opts.do_latest:
            out.append(f"latest:      {self.repodir / 'latest'} -> {self.snap.snap_id}\n")
        sys.stdout.write("".join(out))

    #-- claim -----------------------------------------------------------------

    def claim(self) -> None:
        assert self.snap
        opts = self.opts
        latest = self.repodir / "latest"
        if opts.do_force:
            # 'latest' dangles between here and the final swap if it pointed at us.
            if latest.is_symlink() and os.readlink(latest) == self.snap.snap_id:
                self.warn(
                    f"'latest' points at {self.snap.snap_id} and will dangle "
                    f"until this run finishes"
                )
            external.rmtree(self.snap.path)

        ensure_owned(self.snap.path)
        ensure_owned(self.snap.meta)
        self.claimed = True
        self.snap.set_status(STATUS_IN_PROGRESS)

        self.snap.env_put("repoid", opts.repoid)
        self.snap.env_put("snapshot", self.snap.snap_id)
        self.snap.env_put("argv", f"{self.prog} {' '.join(sys.argv[1:])}")
        self.snap.env_put("started", now_iso())
        self.snap.env_put("seed", self.seed_id or "")
        self.snap.env_put("arches", " ".join(self.arches))
        self.snap.env_put("group", settings.group)
        self.snap.env_put("umask", settings.umask)

    #-- the work --------------------------------------------------------------

    def seed(self) -> None:
        """Hardlink every top-level entry of the seed except repodata/.

        The glob skips .meta/ for free, so nothing under .meta is ever shared between
        snapshots -- logs and status can be rewritten without touching the seed.
        """
        assert self.snap
        self.set_stage("seed")
        if self.resuming:
            return
        if not self.seed_id:
            self.say(f"no seed; downloading {self.opts.repoid} in full")
            return

        seed_path = self.repodir / self.seed_id
        self.say(f"seeding {self.snap.snap_id} from {self.seed_id}")
        for entry in sorted(seed_path.iterdir()):
            if entry.name == "repodata" or entry.name.startswith("."):
                continue
            if external.hardlink_tree(entry, self.snap.path) != 0:
                raise Die(
                    EX_FS,
                    f"hardlink seed failed (is {self.repodir} on one filesystem?)",
                )

    def verify_seed(self) -> None:
        """Between seeding and reposync: links exist, nothing is downloaded yet."""
        assert self.snap
        if self.resuming or not self.seed_id:
            return
        self.set_stage("verify")
        if not self.opts.do_seed_verify:
            self.snap.env_put("seed_verified", "skipped")
        else:
            result = verify.verify_seed(
                seed_dir=self.repodir / self.seed_id,
                snap_dir=self.snap.path,
                seed_id=self.seed_id,
                repoid=self.opts.repoid,
                conf=self.conf,
                cachedir=repos.dnf_cachedir(self.conf),
                say=self.say,
                warn=self.warn,
            )
            if result.verified:
                if result.republished:
                    self.snap.env_put("republished", result.republished)
                self.snap.env_put("seed_verified", "yes")
            else:
                # Say so plainly rather than let a failed comparison look clean.
                if result.reason:
                    self.warn(result.reason)
                self.warn(f"seed {self.seed_id} was NOT verified; a republished "
                          f"package could be")
                self.warn("rewritten in place, changing that snapshot.  Continuing anyway.")
                self.snap.env_put("seed_verified", "no")
        verify.record_seed_state(self.snap.path)

    def reposync(self, cmd: list[str]) -> None:
        assert self.snap
        self.set_stage("reposync")
        self.say(f"syncing {self.opts.repoid} into {self.snap.path}")
        rc = external.run_tee(cmd, self.snap.meta / "reposync.log", self.opts.quiet)
        self.snap.env_put("reposync_exit", rc)
        if rc != 0:
            raise SystemExit(EX_REPOSYNC)

        mutated = verify.check_seed_mutation(self.snap.path)
        if mutated:
            out = self.snap.meta / verify.MUTATED_LIST
            self.snap.env_put("seed_mutated", len(mutated))
            self.warn("")
            self.warn(f"WARNING: reposync rewrote {len(mutated)} file(s) through "
                      f"inodes shared with {self.seed_id}.")
            self.warn(f"Snapshot {self.opts.repoid}/{self.seed_id} has been changed "
                      f"in place and no longer holds what")
            self.warn("it did when it completed, though its status still says "
                      "complete.  This run's")
            self.warn(f"own snapshot is correct.  Affected paths: {out}")
            self.warn(f"Most likely those files were already corrupt in "
                      f"{self.seed_id}, which is why they")
            self.warn("failed checksum and were re-fetched.")

    def archive_metadata(self) -> None:
        assert self.snap
        self.set_stage("metadata")
        archive = self.snap.meta / "upstream-repodata"
        external.rmtree(archive)
        repodata = self.snap.path / "repodata"
        if repodata.is_dir():
            os.rename(repodata, archive)
            self.snap.env_put(
                "upstream_revision", verify.repomd_revision(archive / "repomd.xml")
            )
        else:
            self.warn("upstream provided no repodata/ (is --download-metadata supported?)")
        # Never let a stale tree survive into createrepo_c.
        external.rmtree(repodata)

    def createrepo(self, cmd: list[str]) -> None:
        assert self.snap
        self.set_stage("createrepo")
        if not self.opts.do_createrepo:
            return
        self.say("regenerating metadata")
        log = self.snap.meta / "createrepo.log"
        rc = external.run_to_log(cmd, log)
        if not self.opts.quiet:
            sys.stdout.write(external.tail(log, 3))
        self.snap.env_put("createrepo_exit", rc)
        if rc != 0:
            raise SystemExit(EX_CREATEREPO)

    def finalize(self) -> None:
        assert self.snap
        self.set_stage("finalize")

        # Before the status says complete, so a complete snapshot always satisfies
        # the contract the next run will hold it to.  A second walk of a tree this
        # stage walks anyway, but keeping it separate is clearer than threading two
        # different traversals together.
        fixed = normalise_modes(self.snap.path)
        if fixed:
            self.say(f"normalised modes on {fixed} entries")

        count = write_rpm_list(self.snap.path)
        self.snap.env_put("rpms", count)
        self.snap.env_put("bytes", external.disk_usage(self.snap.path))
        self.snap.env_put("dnf_version", external.tool_version(["dnf", "--version"],
                                                               merge_stderr=False))
        self.snap.env_put("createrepo_version",
                          external.tool_version(["createrepo_c", "--version"]))
        self.snap.env_put("finished", now_iso())
        self.snap.set_status(STATUS_COMPLETE)

        if self.opts.do_latest:
            tmp = self.repodir / ".latest.tmp"
            if tmp.exists() or tmp.is_symlink():
                os.unlink(tmp)
            os.symlink(self.snap.snap_id, tmp)
            os.replace(tmp, self.repodir / "latest")

        self.say(f"{self.opts.repoid}/{self.snap.snap_id} complete ({count} rpms)")

    def prune(self) -> None:
        """Only complete snapshots are counted and removed.

        Failed ones are evidence and are left alone, but they are reported so they do
        not accumulate unnoticed.
        """
        assert self.snap
        self.set_stage("prune")
        if self.opts.keep <= 0:
            return
        complete, stale = [], []
        for snap_id in snapshot_ids(self.repodir):
            if status_of(self.repodir / snap_id) == STATUS_COMPLETE:
                complete.append(snap_id)
            else:
                stale.append(snap_id)

        for victim in complete[: max(0, len(complete) - self.opts.keep)]:
            if victim == self.snap.snap_id:
                continue
            self.say(f"pruning {self.opts.repoid}/{victim}")
            external.rmtree(self.repodir / victim)

        if stale:
            self.warn(f"not pruned (incomplete): {' '.join(stale)}")

    #-- failure recording -----------------------------------------------------

    def record_failure(self, code: int) -> None:
        """What the shell's EXIT trap did.

        A clean failure records the stage and exit code, flips status to failed, and
        prints the same report the next run would print.  SIGKILL cannot be caught;
        that case is what the in_progress status is for.
        """
        if not self.claimed or not self.snap:
            return
        if self.snap.status() != STATUS_IN_PROGRESS:
            return
        self.snap.env_put("failed_stage", self.stage)
        self.snap.env_put("failed_exit", code)
        self.snap.env_put("finished", now_iso())
        self.snap.set_status(STATUS_FAILED)
        sys.stderr.write("\n")
        sys.stderr.write(report_failure(self.snap, STATUS_FAILED, self.prog))

    #-- orchestration ---------------------------------------------------------

    def execute(self) -> int:
        self.preflight()
        self.take_lock()
        self.resolve_snapshot()
        self.note_problems()
        state = self.dispatch_on_status()
        self.resolve_seed(state)

        assert self.snap
        dnf_cmd = external.reposync_cmd(
            self.conf, self.opts.repoid, self.snap.path, self.arches
        )
        createrepo = external.createrepo_cmd(self.cachedir, self.snap.path)

        if self.opts.dry_run:
            self.print_dry_run(state, dnf_cmd, createrepo)
            return EX_OK

        self.claim()
        self.seed()
        self.verify_seed()
        self.reposync(dnf_cmd)
        self.archive_metadata()
        self.createrepo(createrepo)
        self.finalize()
        self.prune()
        return EX_OK


def _install_signal_handlers() -> None:
    """INT -> 130, TERM -> 143, matching the shell's traps.

    Raising from the handler lets the try/finally below record the failure, which is
    what `trap 'exit 130' INT` achieved by falling through to the EXIT trap.
    """

    def handler(signum, _frame):
        raise SystemExit(130 if signum == signal.SIGINT else 143)

    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)


def run(opts: Options, prog: str) -> int:
    _install_signal_handlers()
    runner = Runner(opts, prog)
    try:
        return runner.execute()
    except Die as exc:
        runner.warn(exc.message)
        runner.record_failure(exc.code)
        return exc.code
    except OwnershipError as exc:
        for line in exc.lines:
            runner.warn(line)
        if exc.help_target is not None:
            sys.stderr.write(ownership_help(exc.help_target))
        runner.record_failure(EX_FS)
        return EX_FS
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else EX_OK
        if code:
            runner.record_failure(code)
        return code
    except KeyboardInterrupt:
        runner.record_failure(130)
        return 130
    except Exception as exc:                      # no tracebacks at the user
        runner.warn(f"unexpected error: {exc}")
        runner.record_failure(EX_FS)
        return EX_FS
