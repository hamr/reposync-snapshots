"""Push one complete snapshot to a Nexus raw repository.

Separate from the sync flow on purpose.  Publishing acts on a snapshot that already
exists, possibly days later and after testing; a failed upload says nothing about
whether the snapshot is good, so it must never touch .meta/status; and it holds its
own lock so an upload cannot block the next sync.

No local record is kept of what has been published.  Nexus is asked instead, which
cannot drift and makes an interrupted upload resume by itself.
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from . import EX_FS, EX_NEXUS, EX_OK, EX_STATE, EX_USAGE
from . import external
from .nexus import Credentials, Nexus, NexusError, valid_repo_name
from .snapshot import STATUS_COMPLETE, Snapshot, snapshot_files, status_of


class PublishError(Exception):
    """Anything that should stop the publish, with the exit code to use."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class Plan:
    """What a publish would do, so --dry-run and the real run agree by construction."""

    repository: str
    create: bool
    upload: list[str] = field(default_factory=list)
    already: int = 0


def repo_name_for(repoid: str, snap_id: str) -> str:
    return f"{repoid}-{snap_id}"


def local_manifest(snap: Snapshot) -> list[str]:
    """Every file to publish, snapshot-relative, sorted for a stable report.

    .meta/ is included.  It costs almost nothing beside the packages and it carries
    upstream-repodata/ -- upstream's *signed* repomd.xml -- so provenance travels
    with the snapshot and the published tree is byte-identical to the local one.
    dnf never looks at it.
    """
    return sorted(snapshot_files(snap.path, include_meta=True))


def check_publishable(snap: Snapshot) -> None:
    """Refuse anything that is not a complete, intact snapshot."""
    state = status_of(snap.path)
    if state != STATUS_COMPLETE:
        raise PublishError(
            EX_STATE,
            f"{snap.repoid}/{snap.snap_id} is {state}; only complete snapshots "
            f"can be published",
        )


def check_intact(snap: Snapshot) -> None:
    """Compare the tree against the inventory the run recorded.

    Costs a walk and no hashing.  It catches a snapshot that changed after it
    completed -- a seed written through a shared inode, a half-finished prune, a
    stray deletion -- before that gets copied into Nexus and published as though it
    were the thing the run produced.
    """
    recorded = snap.meta / "rpms.list"
    try:
        expected = set(recorded.read_text().splitlines())
    except OSError:
        raise PublishError(EX_FS, f"{snap.snap_id} has no .meta/rpms.list to check against")

    present = {p for p in snapshot_files(snap.path) if p.endswith(".rpm")}
    missing = sorted(expected - present)
    extra = sorted(present - expected)
    if missing or extra:
        detail = []
        if missing:
            detail.append(f"{len(missing)} missing (e.g. {missing[0]})")
        if extra:
            detail.append(f"{len(extra)} unexpected (e.g. {extra[0]})")
        raise PublishError(
            EX_FS,
            f"{snap.repoid}/{snap.snap_id} no longer matches its own rpms.list: "
            + ", ".join(detail),
        )


def build_plan(nexus: Nexus, repository: str, manifest: list[str]) -> Plan:
    """Diff the manifest against what Nexus already holds.

    An asset in Nexus that is not in the manifest is left alone and not reported as
    an error: the repository is ours by name, but deleting from it is not this
    tool's job.
    """
    if nexus.repository_exists(repository):
        remote = set(nexus.assets(repository))
        missing = [path for path in manifest if path not in remote]
        return Plan(repository, create=False, upload=missing,
                    already=len(manifest) - len(missing))
    return Plan(repository, create=True, upload=list(manifest))


def execute(
    nexus: Nexus,
    plan: Plan,
    snap: Snapshot,
    blob_store: str,
    say: Callable[[str], None],
) -> None:
    if plan.create:
        say(f"creating raw repository {plan.repository}")
        nexus.create_raw_hosted(plan.repository, blob_store)

    total = len(plan.upload)
    for index, relpath in enumerate(plan.upload, start=1):
        nexus.upload(plan.repository, relpath, snap.path / relpath)
        if index % 100 == 0 or index == total:
            say(f"uploaded {index}/{total}")


def publish(
    snap: Snapshot,
    repository: str,
    blob_store: str,
    nexus_url: Optional[str],
    dry_run: bool,
    lockfile: Path,
    say: Callable[[str], None],
) -> int:
    """The whole flow.  Returns an exit code."""
    # Credentials and the repository name are checked before anything touches the
    # filesystem.  Both checks are free, and the two that follow each walk the whole
    # snapshot -- on a few thousand packages that is a noticeable wait to sit
    # through only to be told NEXUS_TOKEN was never set.
    try:
        creds = Credentials.resolve(nexus_url)
    except NexusError as exc:
        raise PublishError(EX_USAGE, str(exc))
    nexus = Nexus(creds)

    if not valid_repo_name(repository):
        raise PublishError(
            EX_USAGE,
            f"not a usable Nexus repository name: {repository}",
        )

    check_publishable(snap)
    check_intact(snap)

    manifest = local_manifest(snap)
    if not manifest:
        raise PublishError(EX_FS, f"{snap.snap_id} contains no files to publish")

    if dry_run:
        # No lock: a dry run only reads, and must leave nothing behind.
        try:
            plan = build_plan(nexus, repository, manifest)
        except NexusError as exc:
            raise PublishError(EX_NEXUS, str(exc))
        print(f"nexus:    {creds.url}")
        print(f"repo:     {plan.repository}")
        print(f"create:   {'yes' if plan.create else 'no (exists)'}")
        print(f"snapshot: {snap.path}")
        print(f"files:    {len(manifest)}")
        print(f"upload:   {len(plan.upload)}")
        print(f"skip:     {plan.already} already present")
        return EX_OK

    # A lock of its own, so two publishes cannot collide while publishing still
    # never blocks a sync.  Released on the way out, unlike the sync lock: this is
    # a self-contained operation and may run more than once in a process.
    lock = external.RepoLock(lockfile)
    try:
        lock.acquire()
    except external.LockBusy:
        raise PublishError(
            EX_FS, f"another publish is already running (lock: {lockfile})"
        )

    try:
        try:
            plan = build_plan(nexus, repository, manifest)
        except NexusError as exc:
            raise PublishError(EX_NEXUS, str(exc))

        if not plan.create and not plan.upload:
            say(f"{plan.repository} is already complete "
                f"({plan.already} files); nothing to do")
            return EX_OK

        try:
            execute(nexus, plan, snap, blob_store, say)
        except NexusError as exc:
            raise PublishError(EX_NEXUS, str(exc))

        say(
            f"published {snap.repoid}/{snap.snap_id} to {plan.repository} "
            f"({len(plan.upload)} uploaded, {plan.already} already present)"
        )
        return EX_OK
    finally:
        lock.release()
