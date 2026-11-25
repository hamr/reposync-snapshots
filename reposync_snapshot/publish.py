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

from . import EX_FS, EX_NEXUS, EX_OK, EX_STATE, EX_USAGE, NEXUS_BLOB_STORE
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
    # path -> asset id, for files --replace must remove before re-uploading.  The
    # repository's write policy is ALLOW_ONCE, so an existing asset cannot be
    # overwritten; replacing one means deleting it first.
    to_delete: dict[str, str] = field(default_factory=dict)


def repo_name_for(repoid: str, snap_id: str) -> str:
    return f"{repoid}-{snap_id}"


def group_name_for(repoid: str) -> str:
    """The snapshot repository name without the appended id.

    So snapshots live in sdr-basesystem-2026-11-20.1 and clients point at plain
    sdr-basesystem, which is the group.  The baseurl never changes; what it
    resolves to does.
    """
    return repoid


def promote(
    nexus: Nexus, group: str, member: str, say: Callable[[str], None]
) -> None:
    """Point the group at one snapshot repository, creating it if absent."""
    try:
        current = nexus.group_members(group)
    except NexusError as exc:
        raise PublishError(EX_NEXUS, str(exc))

    if current == [member]:
        say(f"group {group} already serves {member}")
        return

    try:
        nexus.point_group(group, member, create=current is None)
    except NexusError as exc:
        raise PublishError(EX_NEXUS, str(exc))

    if current is None:
        say(f"created group {group}, serving {member}")
    else:
        say(f"group {group} now serves {member} (was {', '.join(current) or 'empty'})")


def local_manifest(snap: Snapshot) -> list[str]:
    """Every file to publish, snapshot-relative, sorted for a stable report.

    .meta/ is included.  It costs almost nothing beside the packages and it carries
    upstream-repodata/ -- upstream's *signed* repomd.xml -- so provenance travels
    with the snapshot and the published tree is byte-identical to the local one.
    dnf never looks at it.
    """
    return sorted(snapshot_files(snap.path, include_meta=True))


def blob_store_help(name: str, url: str) -> str:
    """How to create the blob store, for someone who has just been told it is absent.

    Deliberately instructions rather than an API call this makes itself.  A blob
    store allocates storage and picks a type and a path; that is appliance
    administration, and getting it wrong is worse than not doing it.  Same posture
    as the ownership checks -- say exactly what to run, then stop.
    """
    return f"""

Create it once, as an administrator.  In the Nexus UI:

    Administration -> Repository -> Blob Stores -> Create Blob Store
    type: File     name: {name}

Or over the API, choosing a path that suits the appliance:

    curl -u "$NEXUS_USER:$NEXUS_TOKEN" -X POST \\
        -H 'Content-Type: application/json' \\
        '{url.rstrip('/')}/service/rest/v1/blobstores/file' \\
        -d '{{"name":"{name}","path":"/nexus-data/blobs/{name}"}}'

Then re-run this command.  Nothing has been changed.
"""


def check_blob_store(nexus: Nexus, name: str, url: str) -> None:
    """Refuse if the blob store a new repository would be created in is absent.

    Costs one GET, and buys a failure that names the blob store up front instead
    of a 400 from repository creation after the snapshot has been walked twice.
    """
    try:
        existing = nexus.blob_stores()
    except NexusError as exc:
        raise PublishError(EX_NEXUS, str(exc))
    if name not in existing:
        raise PublishError(
            EX_NEXUS,
            f"blob store '{name}' does not exist on this appliance "
            f"(found: {', '.join(sorted(existing)) or 'none'})"
            + blob_store_help(name, url),
        )


def local_problem(snap: Snapshot) -> Optional[PublishError]:
    """Why the local copy cannot be published, or None if it can.

    Returns the error rather than raising it, so the caller can decide once
    whether to fail or to fall back to promoting what Nexus already holds.  The
    original exit code travels with it: a tree that no longer matches its
    rpms.list is still a filesystem error, not a state one.
    """
    if not snap.path.is_dir():
        return PublishError(EX_STATE, f"snapshot not found: {snap.path}")
    try:
        check_publishable(snap)
        check_intact(snap)
    except PublishError as exc:
        return exc
    return None


def promote_only(
    nexus: Nexus,
    group: str,
    repository: str,
    snap: Snapshot,
    dry_run: bool,
    lockfile: Path,
    say: Callable[[str], None],
) -> int:
    """Move the group with no local snapshot to publish.

    Reached when --promote names a snapshot that is no longer on disk -- pruned
    by --keep, most likely, which is exactly the snapshot a rollback wants.
    Rollback would otherwise only reach back as far as the retention window.

    Promotion needs nothing local; what is given up is the intactness check, so
    this takes Nexus's word that the repository is complete.  It was checked
    when it was published, and there is no local copy left to check it against.
    """
    try:
        exists = nexus.repository_exists(repository)
    except NexusError as exc:
        raise PublishError(EX_NEXUS, str(exc))
    if not exists:
        raise PublishError(
            EX_STATE,
            f"no local copy of {snap.snap_id}, and no {repository} in Nexus "
            f"either; nothing to promote",
        )

    if dry_run:
        print(f"nexus:    {nexus.base}")
        print(f"repo:     {repository}  (no local copy; not re-checked)")
        print(f"upload:   0")
        print(f"promote:  group {group} -> {repository}")
        return EX_OK

    # The same lock a publish takes, so promotions serialise against each other
    # and against an upload of the same series.  Its directory is gone only if
    # every snapshot was pruned, in which case there is nothing to serialise
    # with and nothing to lock against.
    lock = None
    if lockfile.parent.is_dir():
        lock = external.RepoLock(lockfile)
        try:
            lock.acquire()
        except external.LockBusy:
            raise PublishError(
                EX_FS, f"another publish is already running (lock: {lockfile})"
            )
    try:
        say(f"promoting {repository} as it stands in Nexus")
        promote(nexus, group, repository, say)
        return EX_OK
    finally:
        if lock is not None:
            lock.release()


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


def build_plan(
    nexus: Nexus, repository: str, manifest: list[str], replace: bool = False
) -> Plan:
    """Diff the manifest against what Nexus already holds.

    An asset in Nexus that is not in the manifest is left alone, with or without
    --replace, and not reported as an error: the repository is ours by name, but
    deciding what else may live in it is not this tool's job.

    With replace, nothing counts as already present -- every file in the manifest
    is uploaded, and any that exists is deleted first.
    """
    if not nexus.repository_exists(repository):
        return Plan(repository, create=True, upload=list(manifest))

    remote = nexus.asset_ids(repository)
    if replace:
        return Plan(
            repository,
            create=False,
            upload=list(manifest),
            to_delete={path: remote[path] for path in manifest if path in remote},
        )

    missing = [path for path in manifest if path not in remote]
    return Plan(repository, create=False, upload=missing,
                already=len(manifest) - len(missing))


def execute(
    nexus: Nexus,
    plan: Plan,
    snap: Snapshot,
    say: Callable[[str], None],
) -> None:
    if plan.create:
        say(f"creating raw repository {plan.repository}")
        nexus.create_raw_hosted(plan.repository)

    if plan.to_delete:
        say(f"removing {len(plan.to_delete)} existing asset(s) to re-upload")
        for asset_id in plan.to_delete.values():
            nexus.delete_asset(asset_id)

    total = len(plan.upload)
    for index, relpath in enumerate(plan.upload, start=1):
        nexus.upload(plan.repository, relpath, snap.path / relpath)
        if index % 100 == 0 or index == total:
            say(f"uploaded {index}/{total}")


def publish(
    snap: Snapshot,
    repository: str,
    nexus_url: Optional[str],
    replace: bool,
    group: Optional[str],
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

    # Before the local checks, which walk the whole snapshot: this is one GET,
    # and the blob store is needed either way, since creating a group names it
    # too.
    check_blob_store(nexus, NEXUS_BLOB_STORE, creds.url)

    # The local checks below exist to protect the *upload*.  Promotion is a
    # Nexus operation and the local tree is beside the point, so when the copy
    # on disk cannot be published -- gone, incomplete, or no longer matching
    # its own rpms.list -- promoting still works and promotes what Nexus has.
    #
    # Without this, deleting a damaged snapshot would make promotion start
    # working, which is a perverse thing to reward.  Without --promote there is
    # nothing to do either way, so that stays an error.
    unusable = local_problem(snap)
    if unusable is not None:
        if not group:
            raise unusable
        say(f"{unusable.message}; promoting what is in Nexus instead")
        return promote_only(nexus, group, repository, snap, dry_run, lockfile, say)

    manifest = local_manifest(snap)
    if not manifest:
        raise PublishError(EX_FS, f"{snap.snap_id} contains no files to publish")

    if dry_run:
        # No lock: a dry run only reads, and must leave nothing behind.
        try:
            plan = build_plan(nexus, repository, manifest, replace)
        except NexusError as exc:
            raise PublishError(EX_NEXUS, str(exc))
        print(f"nexus:    {creds.url}")
        print(f"repo:     {plan.repository}")
        print(f"create:   {'yes' if plan.create else 'no (exists)'}")
        print(f"snapshot: {snap.path}")
        print(f"files:    {len(manifest)}")
        print(f"upload:   {len(plan.upload)}")
        print(f"replace:  {len(plan.to_delete)} existing asset(s) removed first")
        print(f"skip:     {plan.already} already present")
        print(f"promote:  {f'group {group} -> {plan.repository}' if group else 'no'}")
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
            plan = build_plan(nexus, repository, manifest, replace)
        except NexusError as exc:
            raise PublishError(EX_NEXUS, str(exc))

        # Note this does not return early even when there is nothing to upload:
        # promotion still has to happen.  That is what makes a rollback work --
        # promoting an older snapshot that is already in Nexus uploads nothing
        # and moves the group.
        if not plan.create and not plan.upload:
            say(f"{plan.repository} is already complete "
                f"({plan.already} files); nothing to upload")
            if group:
                promote(nexus, group, plan.repository, say)
            return EX_OK

        try:
            execute(nexus, plan, snap, say)
        except NexusError as exc:
            raise PublishError(EX_NEXUS, str(exc))

        say(
            f"published {snap.repoid}/{snap.snap_id} to {plan.repository} "
            f"({len(plan.upload)} uploaded, {len(plan.to_delete)} replaced, "
            f"{plan.already} already present)"
        )

        # Last, and only once the upload succeeded: a group must never be moved
        # to point at a repository that is not fully there.
        if group:
            promote(nexus, group, plan.repository, say)
        return EX_OK
    finally:
        lock.release()
