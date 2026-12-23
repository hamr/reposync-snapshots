"""The publish flow, end to end against a fake appliance.

These go through publish() rather than the pieces, so the diff, the create-if-absent
decision, the upload and the refusals are tested as they actually compose.

    pytest
"""

import os
import shutil
import stat

import pytest

from reposync_snapshot import EX_FS, EX_NEXUS, EX_OK, EX_STATE, EX_USAGE, external
from reposync_snapshot import publish_run
from reposync_snapshot.publish_cli import PublishOptions
from reposync_snapshot.settings import settings
from reposync_snapshot.publish import (
    PublishError,
    build_plan,
    check_intact,
    check_publishable,
    group_name_for,
    local_manifest,
    publish,
    repo_name_for,
)
from reposync_snapshot.nexus import Credentials, Nexus, NexusError
from reposync_snapshot.snapshot import Snapshot, write_rpm_list

from fake_nexus import FakeNexus

REPO = "sdr-basesystem"
SNAP_ID = "2026-11-20.1"


@pytest.fixture
def snapshot(tmp_path):
    """A complete snapshot with packages, repodata and a matching rpms.list."""
    repodir = tmp_path / "snapshots" / REPO
    snap = Snapshot(repodir, SNAP_ID, REPO)
    (snap.path / ".meta").mkdir(parents=True)
    (snap.path / "Packages").mkdir()
    for name in ["foo-1.0-1.x86_64.rpm", "bar-2.0-1.noarch.rpm"]:
        (snap.path / "Packages" / name).write_text(f"contents of {name}")
    (snap.path / "repodata").mkdir()
    (snap.path / "repodata" / "repomd.xml").write_text("<repomd/>")
    (snap.path / ".meta" / "run.env").write_text("repoid=sdr-basesystem\n")
    write_rpm_list(snap.path)
    snap.set_status("complete")
    return snap


@pytest.fixture
def appliance(monkeypatch):
    with FakeNexus() as fake:
        monkeypatch.setenv("NEXUS_URL", fake.url)
        monkeypatch.setenv("NEXUS_USER", fake.state.user)
        monkeypatch.setenv("NEXUS_TOKEN", fake.state.secret)
        yield fake


def run_publish(snap, appliance, **kw):
    options = dict(
        repository=repo_name_for(REPO, SNAP_ID),
        nexus_url=None,
        replace=False,
        group=None,
        dry_run=False,
        lockfile=snap.repodir / ".publish.lock",
        say=lambda _m: None,
    )
    options.update(kw)
    return publish(snap=snap, **options)


#-- naming and manifest -------------------------------------------------------


def test_repo_name_appends_the_snapshot_id():
    assert repo_name_for(REPO, SNAP_ID) == "sdr-basesystem-2026-11-20.1"


def test_manifest_covers_the_whole_snapshot(snapshot):
    manifest = local_manifest(snapshot)
    assert "Packages/foo-1.0-1.x86_64.rpm" in manifest
    assert "repodata/repomd.xml" in manifest


def test_manifest_includes_meta(snapshot):
    # Always published: cheap beside the packages, and it carries
    # upstream-repodata/ so provenance travels with the snapshot.
    manifest = local_manifest(snapshot)
    assert ".meta/run.env" in manifest
    assert ".meta/rpms.list" in manifest


def test_manifest_is_sorted(snapshot):
    manifest = local_manifest(snapshot)
    assert manifest == sorted(manifest)


#-- refusals ------------------------------------------------------------------


@pytest.mark.parametrize("state", ["failed", "in_progress"])
def test_only_complete_snapshots_publish(snapshot, state):
    snapshot.set_status(state)
    with pytest.raises(PublishError) as caught:
        check_publishable(snapshot)
    assert caught.value.code == EX_STATE
    assert state in caught.value.message


def test_a_snapshot_missing_a_package_is_refused(snapshot):
    # The tree changed after it completed -- a seed written through a shared inode,
    # a half-finished prune.  Refuse before copying that into Nexus.
    (snapshot.path / "Packages" / "foo-1.0-1.x86_64.rpm").unlink()
    with pytest.raises(PublishError) as caught:
        check_intact(snapshot)
    assert caught.value.code == EX_FS
    assert "missing" in caught.value.message


def test_a_snapshot_with_an_unexpected_package_is_refused(snapshot):
    (snapshot.path / "Packages" / "surprise.rpm").write_text("x")
    with pytest.raises(PublishError, match="unexpected"):
        check_intact(snapshot)


def test_a_snapshot_without_rpms_list_is_refused(snapshot):
    (snapshot.meta / "rpms.list").unlink()
    with pytest.raises(PublishError, match="rpms.list"):
        check_intact(snapshot)


def test_an_unusable_repository_name_is_refused_before_any_request(snapshot, appliance):
    with pytest.raises(PublishError) as caught:
        run_publish(snapshot, appliance, repository="has space")
    assert caught.value.code == EX_USAGE
    assert appliance.state.requests == []


def test_missing_credentials_are_refused(snapshot, appliance, monkeypatch):
    monkeypatch.delenv("NEXUS_URL")
    with pytest.raises(PublishError) as caught:
        run_publish(snapshot, appliance)
    assert caught.value.code == EX_USAGE
    assert "NEXUS_URL" in caught.value.message


def test_a_missing_token_is_refused(snapshot, appliance, monkeypatch):
    monkeypatch.delenv("NEXUS_TOKEN")
    with pytest.raises(PublishError) as caught:
        run_publish(snapshot, appliance)
    assert caught.value.code == EX_USAGE
    assert "NEXUS_TOKEN" in caught.value.message


def test_a_missing_blob_store_is_refused_with_instructions(snapshot, appliance):
    appliance.state.blob_stores.discard(settings.nexus_blob_store)
    with pytest.raises(PublishError) as caught:
        run_publish(snapshot, appliance)
    assert caught.value.code == EX_NEXUS
    message = caught.value.message
    assert f"blob store '{settings.nexus_blob_store}' does not exist" in message
    assert "Create Blob Store" in message        # the UI route
    assert "blobstores/file" in message          # and the API one
    assert "Nothing has been changed." in message


def test_a_missing_blob_store_is_caught_before_the_snapshot_is_walked(
    snapshot, appliance
):
    # Break the snapshot too: the blob store should still be what gets reported,
    # which is the whole point of checking it up front rather than discovering it
    # in a 400 from repository creation.
    appliance.state.blob_stores.discard(settings.nexus_blob_store)
    (snapshot.path / "Packages" / "foo-1.0-1.x86_64.rpm").unlink()
    with pytest.raises(PublishError) as caught:
        run_publish(snapshot, appliance)
    assert "blob store" in caught.value.message
    assert "rpms.list" not in caught.value.message


def test_a_missing_blob_store_creates_nothing(snapshot, appliance):
    appliance.state.blob_stores.discard(settings.nexus_blob_store)
    with pytest.raises(PublishError):
        run_publish(snapshot, appliance)
    assert appliance.state.repositories == {}
    assert [r for r in appliance.state.requests if r[0] in ("POST", "PUT")] == []


def test_the_blob_store_check_names_what_does_exist(snapshot, appliance):
    appliance.state.blob_stores = {"default", "other-store"}
    with pytest.raises(PublishError) as caught:
        run_publish(snapshot, appliance)
    assert "default, other-store" in caught.value.message


def test_dry_run_also_refuses_a_missing_blob_store(snapshot, appliance):
    # A dry run that said "would create" when the publish cannot work would be
    # worse than useless.
    appliance.state.blob_stores.discard(settings.nexus_blob_store)
    with pytest.raises(PublishError):
        run_publish(snapshot, appliance, dry_run=True)


def test_credentials_are_checked_before_the_snapshot_is_walked(
    snapshot, appliance, monkeypatch
):
    # Both checks that follow walk the whole tree.  On a few thousand packages
    # that is a noticeable wait to sit through before being told the token was
    # never set -- so break the snapshot too, and assert it is the credentials
    # that get reported.
    monkeypatch.delenv("NEXUS_TOKEN")
    (snapshot.path / "Packages" / "foo-1.0-1.x86_64.rpm").unlink()
    with pytest.raises(PublishError) as caught:
        run_publish(snapshot, appliance)
    assert "NEXUS_TOKEN" in caught.value.message
    assert "rpms.list" not in caught.value.message


def test_a_bad_repository_name_is_also_caught_before_the_walk(
    snapshot, appliance
):
    (snapshot.path / "Packages" / "foo-1.0-1.x86_64.rpm").unlink()
    with pytest.raises(PublishError) as caught:
        run_publish(snapshot, appliance, repository="has space")
    assert "not a usable Nexus repository name" in caught.value.message


#-- the happy path ------------------------------------------------------------


def test_creates_the_repository_and_uploads_everything(snapshot, appliance):
    assert run_publish(snapshot, appliance) == EX_OK
    name = repo_name_for(REPO, SNAP_ID)
    assert name in appliance.state.repositories
    assert appliance.state.paths(name) == [
        ".meta/rpms.list",
        ".meta/run.env",
        ".meta/status",
        "Packages/bar-2.0-1.noarch.rpm",
        "Packages/foo-1.0-1.x86_64.rpm",
        "repodata/repomd.xml",
    ]


def test_uploaded_bytes_match_the_snapshot(snapshot, appliance):
    run_publish(snapshot, appliance)
    stored = appliance.state.assets[repo_name_for(REPO, SNAP_ID)]
    local = (snapshot.path / "Packages" / "foo-1.0-1.x86_64.rpm").read_bytes()
    assert stored["Packages/foo-1.0-1.x86_64.rpm"] == local


def test_meta_reaches_nexus(snapshot, appliance):
    run_publish(snapshot, appliance)
    paths = appliance.state.paths(repo_name_for(REPO, SNAP_ID))
    assert ".meta/run.env" in paths
    assert ".meta/status" in paths


#-- idempotency and resume ----------------------------------------------------


def test_republishing_is_a_no_op(snapshot, appliance):
    run_publish(snapshot, appliance)
    before = len(appliance.state.requests)
    assert run_publish(snapshot, appliance) == EX_OK
    puts_after = [r for r in appliance.state.requests[before:] if r[0] == "PUT"]
    assert puts_after == []


def test_an_interrupted_publish_resumes_where_it_stopped(snapshot, appliance):
    # Fail the second upload, then re-run: only what is actually missing should go,
    # which is the whole reason state is asked of Nexus rather than recorded here.
    appliance.state.fail_upload_number = 2
    with pytest.raises(PublishError) as caught:
        run_publish(snapshot, appliance)
    assert caught.value.code == 6

    name = repo_name_for(REPO, SNAP_ID)
    uploaded_before = set(appliance.state.paths(name))
    assert len(uploaded_before) == 1          # the first one landed

    appliance.state.fail_upload_number = 0
    assert run_publish(snapshot, appliance) == EX_OK
    assert len(appliance.state.paths(name)) == 6


def test_an_existing_repository_is_not_recreated(snapshot, appliance):
    name = repo_name_for(REPO, SNAP_ID)
    appliance.state.add_repository(name)
    run_publish(snapshot, appliance)
    assert [r for r in appliance.state.requests if r[0] == "POST"] == []


def test_extra_assets_in_nexus_are_left_alone(snapshot, appliance):
    # The repository is ours by name, but deleting from it is not this tool's job.
    name = repo_name_for(REPO, SNAP_ID)
    appliance.state.add_repository(name)
    appliance.state.assets[name]["Packages/stranger.rpm"] = b"x"
    run_publish(snapshot, appliance)
    assert "Packages/stranger.rpm" in appliance.state.paths(name)


#-- --replace -----------------------------------------------------------------


def test_allow_once_really_does_refuse_a_plain_reupload(snapshot, appliance):
    # The premise of --replace.  If this ever stops failing, deleting first has
    # become unnecessary and the flag is doing pointless work.
    run_publish(snapshot, appliance)
    client = Nexus(Credentials(appliance.url, appliance.state.user,
                               appliance.state.secret))
    with pytest.raises(NexusError, match="updating assets"):
        client.upload(repo_name_for(REPO, SNAP_ID), "Packages/foo-1.0-1.x86_64.rpm",
                      snapshot.path / "Packages" / "foo-1.0-1.x86_64.rpm")


def test_replace_reuploads_every_file(snapshot, appliance):
    run_publish(snapshot, appliance)
    name = repo_name_for(REPO, SNAP_ID)
    before = len(appliance.state.paths(name))

    assert run_publish(snapshot, appliance, replace=True) == EX_OK
    assert len(appliance.state.paths(name)) == before
    deletes = [r for r in appliance.state.requests if r[0] == "DELETE"]
    assert len(deletes) == before


def test_replace_fixes_wrong_content(snapshot, appliance):
    # What the flag is for: Nexus holds something that is not what the snapshot
    # says.  An ordinary re-run would skip it forever, since the path is present.
    name = repo_name_for(REPO, SNAP_ID)
    run_publish(snapshot, appliance)
    appliance.state.assets[name]["Packages/foo-1.0-1.x86_64.rpm"] = b"truncated"

    assert run_publish(snapshot, appliance) == EX_OK          # no-op, as designed
    assert appliance.state.assets[name]["Packages/foo-1.0-1.x86_64.rpm"] == b"truncated"

    assert run_publish(snapshot, appliance, replace=True) == EX_OK
    assert appliance.state.assets[name]["Packages/foo-1.0-1.x86_64.rpm"] == (
        snapshot.path / "Packages" / "foo-1.0-1.x86_64.rpm"
    ).read_bytes()


def test_replace_on_a_new_repository_deletes_nothing(snapshot, appliance):
    assert run_publish(snapshot, appliance, replace=True) == EX_OK
    assert [r for r in appliance.state.requests if r[0] == "DELETE"] == []


def test_replace_still_leaves_strangers_alone(snapshot, appliance):
    name = repo_name_for(REPO, SNAP_ID)
    appliance.state.add_repository(name)
    appliance.state.assets[name]["Packages/stranger.rpm"] = b"x"
    run_publish(snapshot, appliance, replace=True)
    assert "Packages/stranger.rpm" in appliance.state.paths(name)


def test_replace_resumes_too(snapshot, appliance):
    # A --replace run that dies partway must itself be re-runnable.
    appliance.state.fail_upload_number = 2
    with pytest.raises(PublishError):
        run_publish(snapshot, appliance, replace=True)
    appliance.state.fail_upload_number = 0
    assert run_publish(snapshot, appliance, replace=True) == EX_OK
    assert len(appliance.state.paths(repo_name_for(REPO, SNAP_ID))) == 6


def test_dry_run_reports_what_would_be_replaced(snapshot, appliance, capsys):
    run_publish(snapshot, appliance)
    capsys.readouterr()
    run_publish(snapshot, appliance, replace=True, dry_run=True)
    out = capsys.readouterr().out
    assert "upload:   6" in out
    assert "replace:  6 existing asset(s) removed first" in out


#-- --promote -----------------------------------------------------------------

GROUP_NAME = REPO          # the repo name without the appended snapshot id


def test_group_name_is_the_repo_without_the_snapshot_id():
    assert group_name_for(REPO) == GROUP_NAME
    assert repo_name_for(REPO, SNAP_ID).startswith(group_name_for(REPO) + "-")


def test_publishing_alone_does_not_touch_any_group(snapshot, appliance):
    run_publish(snapshot, appliance)
    assert GROUP_NAME not in appliance.state.repositories


def test_promote_creates_the_group_pointing_at_the_snapshot(snapshot, appliance):
    assert run_publish(snapshot, appliance, group=GROUP_NAME) == EX_OK
    assert appliance.state.members_of(GROUP_NAME) == [repo_name_for(REPO, SNAP_ID)]


def test_a_group_has_exactly_one_member(snapshot, appliance):
    # Several members would merge, first match winning per path, which is no
    # snapshot in particular.  One member is what makes it a pointer.
    run_publish(snapshot, appliance, group=GROUP_NAME)
    assert len(appliance.state.members_of(GROUP_NAME)) == 1


def test_promote_repoints_an_existing_group(snapshot, appliance):
    appliance.state.add_repository("something-older")
    appliance.state.add_group(GROUP_NAME, ["something-older"])
    run_publish(snapshot, appliance, group=GROUP_NAME)
    assert appliance.state.members_of(GROUP_NAME) == [repo_name_for(REPO, SNAP_ID)]


def test_promoting_what_is_already_current_writes_nothing(snapshot, appliance):
    run_publish(snapshot, appliance, group=GROUP_NAME)
    before = len(appliance.state.requests)
    run_publish(snapshot, appliance, group=GROUP_NAME)
    writes = [r for r in appliance.state.requests[before:] if r[0] in ("PUT", "POST")]
    assert writes == []


def test_promoting_an_older_published_snapshot_rolls_back(snapshot, appliance):
    # The rollback path.  The older snapshot must already be fully published --
    # that is what makes the re-run upload nothing and merely move the group.
    older = repo_name_for(REPO, "2026-11-19.0")
    run_publish(snapshot, appliance, repository=older)        # published earlier
    run_publish(snapshot, appliance, group=GROUP_NAME)        # then the newer one
    assert appliance.state.members_of(GROUP_NAME) == [repo_name_for(REPO, SNAP_ID)]

    before = len(appliance.state.requests)
    assert run_publish(snapshot, appliance, repository=older,
                       group=GROUP_NAME) == EX_OK
    assert appliance.state.members_of(GROUP_NAME) == [older]
    uploads = [r for r in appliance.state.requests[before:]
               if r[0] == "PUT" and r[1].startswith("/repository/")]
    assert uploads == []


def test_a_failed_upload_leaves_the_group_where_it_was(snapshot, appliance):
    # A group must never point at a repository that is not fully there.
    appliance.state.add_repository("previous")
    appliance.state.add_group(GROUP_NAME, ["previous"])
    appliance.state.fail_upload_number = 2
    with pytest.raises(PublishError):
        run_publish(snapshot, appliance, group=GROUP_NAME)
    assert appliance.state.members_of(GROUP_NAME) == ["previous"]


def test_promote_refuses_if_the_name_is_taken_by_a_hosted_repository(
    snapshot, appliance
):
    appliance.state.add_repository(GROUP_NAME)        # not a group
    with pytest.raises(PublishError) as caught:
        run_publish(snapshot, appliance, group=GROUP_NAME)
    assert "not a group" in caught.value.message


def test_a_pruned_snapshot_can_still_be_promoted(snapshot, appliance):
    # --keep prunes locally while Nexus keeps the repository, so the snapshot a
    # rollback wants is the one most likely to be gone.  Promotion needs nothing
    # local, so it should still work.
    run_publish(snapshot, appliance)                       # published while it existed
    shutil.rmtree(snapshot.path)
    assert run_publish(snapshot, appliance, group=GROUP_NAME) == EX_OK
    assert appliance.state.members_of(GROUP_NAME) == [repo_name_for(REPO, SNAP_ID)]


def test_a_pruned_snapshot_uploads_nothing(snapshot, appliance):
    run_publish(snapshot, appliance)
    shutil.rmtree(snapshot.path)
    before = len(appliance.state.requests)
    run_publish(snapshot, appliance, group=GROUP_NAME)
    uploads = [r for r in appliance.state.requests[before:]
               if r[0] == "PUT" and r[1].startswith("/repository/")]
    assert uploads == []


def test_a_pruned_snapshot_without_promote_is_still_an_error(snapshot, appliance):
    # Nothing to publish and nothing asked of the group: that is a mistake.
    run_publish(snapshot, appliance)
    shutil.rmtree(snapshot.path)
    with pytest.raises(PublishError) as caught:
        run_publish(snapshot, appliance)
    assert caught.value.code == EX_STATE
    assert "snapshot not found" in caught.value.message


@pytest.mark.parametrize("damage", ["incomplete", "rotted"])
def test_an_unusable_local_copy_can_still_be_promoted(snapshot, appliance, damage):
    # The local checks protect the upload, not the promotion.  Without this,
    # deleting a damaged snapshot would make promotion start working, which is a
    # perverse thing to reward.
    run_publish(snapshot, appliance)                 # published while it was good
    if damage == "incomplete":
        snapshot.set_status("failed")
    else:
        (snapshot.path / "Packages" / "foo-1.0-1.x86_64.rpm").unlink()

    assert run_publish(snapshot, appliance, group=GROUP_NAME) == EX_OK
    assert appliance.state.members_of(GROUP_NAME) == [repo_name_for(REPO, SNAP_ID)]


@pytest.mark.parametrize("damage", ["incomplete", "rotted"])
def test_an_unusable_local_copy_uploads_nothing(snapshot, appliance, damage):
    run_publish(snapshot, appliance)
    if damage == "incomplete":
        snapshot.set_status("failed")
    else:
        (snapshot.path / "Packages" / "foo-1.0-1.x86_64.rpm").unlink()
    before = len(appliance.state.requests)
    run_publish(snapshot, appliance, group=GROUP_NAME)
    uploads = [r for r in appliance.state.requests[before:]
               if r[0] == "PUT" and r[1].startswith("/repository/")]
    assert uploads == []


def test_an_unusable_local_copy_without_promote_keeps_its_own_exit_code(
    snapshot, appliance
):
    # Falling back must not flatten the reasons: a tree that no longer matches
    # rpms.list is a filesystem error, an incomplete one is a state error.
    (snapshot.path / "Packages" / "foo-1.0-1.x86_64.rpm").unlink()
    with pytest.raises(PublishError) as caught:
        run_publish(snapshot, appliance)
    assert caught.value.code == EX_FS

    snapshot.set_status("failed")
    with pytest.raises(PublishError) as caught:
        run_publish(snapshot, appliance)
    assert caught.value.code == EX_STATE


def test_promote_only_takes_the_publish_lock(snapshot, appliance):
    run_publish(snapshot, appliance)
    shutil.rmtree(snapshot.path)
    held = external.RepoLock(snapshot.repodir / ".publish.lock")
    held.acquire()
    try:
        with pytest.raises(PublishError) as caught:
            run_publish(snapshot, appliance, group=GROUP_NAME)
        assert caught.value.code == EX_FS
        assert "already running" in caught.value.message
    finally:
        held.release()
    # and the group was not moved while the lock was held
    assert GROUP_NAME not in appliance.state.repositories


def test_promote_only_releases_the_lock(snapshot, appliance):
    run_publish(snapshot, appliance)
    shutil.rmtree(snapshot.path)
    run_publish(snapshot, appliance, group=GROUP_NAME)
    assert run_publish(snapshot, appliance, group=GROUP_NAME) == EX_OK


def test_promoting_something_in_neither_place_is_refused(snapshot, appliance):
    shutil.rmtree(snapshot.path)
    with pytest.raises(PublishError) as caught:
        run_publish(snapshot, appliance, group=GROUP_NAME)
    assert caught.value.code == EX_STATE
    assert "nothing to promote" in caught.value.message


def test_a_pruned_snapshot_dry_run_says_it_was_not_rechecked(
    snapshot, appliance, capsys
):
    run_publish(snapshot, appliance)
    shutil.rmtree(snapshot.path)
    capsys.readouterr()
    run_publish(snapshot, appliance, group=GROUP_NAME, dry_run=True)
    out = capsys.readouterr().out
    assert "no local copy; not re-checked" in out
    assert "upload:   0" in out
    assert GROUP_NAME not in appliance.state.repositories


def test_dry_run_reports_the_promotion_without_making_it(snapshot, appliance, capsys):
    run_publish(snapshot, appliance, group=GROUP_NAME, dry_run=True)
    assert f"promote:  group {GROUP_NAME} ->" in capsys.readouterr().out
    assert GROUP_NAME not in appliance.state.repositories


def test_dry_run_says_no_when_not_promoting(snapshot, appliance, capsys):
    run_publish(snapshot, appliance, dry_run=True)
    assert "promote:  no" in capsys.readouterr().out


#-- planning and dry run ------------------------------------------------------


def test_plan_reports_a_partial_upload(snapshot, appliance):
    name = repo_name_for(REPO, SNAP_ID)
    appliance.state.add_repository(name)
    appliance.state.assets[name]["repodata/repomd.xml"] = b"<repomd/>"
    client = Nexus(Credentials(appliance.url, appliance.state.user,
                               appliance.state.secret))
    plan = build_plan(client, name, local_manifest(snapshot))
    assert plan.create is False
    assert plan.already == 1
    assert "repodata/repomd.xml" not in plan.upload      # the one already there
    assert sorted(plan.upload) == [
        ".meta/rpms.list",
        ".meta/run.env",
        ".meta/status",
        "Packages/bar-2.0-1.noarch.rpm",
        "Packages/foo-1.0-1.x86_64.rpm",
    ]


def test_dry_run_changes_nothing(snapshot, appliance, capsys):
    assert run_publish(snapshot, appliance, dry_run=True) == EX_OK
    assert appliance.state.repositories == {}
    assert [r for r in appliance.state.requests if r[0] in ("PUT", "POST")] == []
    out = capsys.readouterr().out
    assert "upload:   6" in out


def test_dry_run_takes_no_lock(snapshot, appliance):
    run_publish(snapshot, appliance, dry_run=True)
    assert not (snapshot.repodir / ".publish.lock").exists()


def test_the_publish_lock_is_separate_from_the_sync_lock(snapshot, appliance):
    run_publish(snapshot, appliance)
    assert (snapshot.repodir / ".publish.lock").exists()
    assert not (snapshot.repodir / ".lock").exists()


def test_the_publish_lock_is_group_writable(snapshot, appliance, monkeypatch, tmp_path):
    # Whoever publishes first creates the lock, and everyone after them has to
    # open that same file for writing.  Under the operator's own umask the first
    # publish would lock out the rest of the group -- and the lock cannot be
    # removed on the way out to dodge this, because unlinking it while another
    # publish waits on the inode is exactly how two publishes end up running.
    #
    # Through publish_run rather than publish(), because the umask belongs to
    # the entry point: a test against publish() would pass either way.
    monkeypatch.delenv("UMASK", raising=False)      # the file is what is under test
    config = tmp_path / "reposync.conf"
    config.write_text('[site]\numask = "0002"\n')

    was = os.umask(0o022)                           # an unhelpful inherited umask
    try:
        options = PublishOptions(
            repoid=REPO,
            snapshot_id=SNAP_ID,
            nexus_url=appliance.url,
            config=str(config),
            snapshot_root=str(snapshot.repodir.parent),
            quiet=True,
        )
        assert publish_run.run(options, "reposync-publish") == EX_OK
    finally:
        os.umask(was)

    lock = snapshot.repodir / ".publish.lock"
    assert stat.S_IMODE(os.stat(lock).st_mode) == 0o664


def test_a_concurrent_publish_is_refused(snapshot, appliance):
    held = external.RepoLock(snapshot.repodir / ".publish.lock")
    held.acquire()
    try:
        with pytest.raises(PublishError) as caught:
            run_publish(snapshot, appliance)
        assert caught.value.code == EX_FS
        assert "already running" in caught.value.message
    finally:
        held.release()


def test_the_lock_is_released_so_a_second_publish_can_run(snapshot, appliance):
    # flock is per open file description, so without an explicit release a second
    # acquire in the same process would block on the first.  The sync tool never
    # releases -- it wants orphans to keep the lock -- but publishing must.
    run_publish(snapshot, appliance)
    assert run_publish(snapshot, appliance) == EX_OK


def test_the_lock_is_released_even_when_the_upload_fails(snapshot, appliance):
    appliance.state.fail_upload_number = 1
    with pytest.raises(PublishError):
        run_publish(snapshot, appliance)
    appliance.state.fail_upload_number = 0
    assert run_publish(snapshot, appliance) == EX_OK
