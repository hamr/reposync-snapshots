"""The publish flow, end to end against a fake appliance.

These go through publish() rather than the pieces, so the diff, the create-if-absent
decision, the upload and the refusals are tested as they actually compose.

    pytest
"""

import pytest

from reposync_snapshot import (
    EX_FS, EX_NEXUS, EX_OK, EX_STATE, EX_USAGE, NEXUS_BLOB_STORE, external,
)
from reposync_snapshot.publish import (
    PublishError,
    build_plan,
    check_intact,
    check_publishable,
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
        clobber=False,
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
    appliance.state.blob_stores.discard(NEXUS_BLOB_STORE)
    with pytest.raises(PublishError) as caught:
        run_publish(snapshot, appliance)
    assert caught.value.code == EX_NEXUS
    message = caught.value.message
    assert f"blob store '{NEXUS_BLOB_STORE}' does not exist" in message
    assert "Create Blob Store" in message        # the UI route
    assert "blobstores/file" in message          # and the API one
    assert "Nothing has been changed." in message


def test_a_missing_blob_store_is_caught_before_the_snapshot_is_walked(
    snapshot, appliance
):
    # Break the snapshot too: the blob store should still be what gets reported,
    # which is the whole point of checking it up front rather than discovering it
    # in a 400 from repository creation.
    appliance.state.blob_stores.discard(NEXUS_BLOB_STORE)
    (snapshot.path / "Packages" / "foo-1.0-1.x86_64.rpm").unlink()
    with pytest.raises(PublishError) as caught:
        run_publish(snapshot, appliance)
    assert "blob store" in caught.value.message
    assert "rpms.list" not in caught.value.message


def test_a_missing_blob_store_creates_nothing(snapshot, appliance):
    appliance.state.blob_stores.discard(NEXUS_BLOB_STORE)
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
    appliance.state.blob_stores.discard(NEXUS_BLOB_STORE)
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


#-- --clobber -----------------------------------------------------------------


def test_allow_once_really_does_refuse_a_plain_reupload(snapshot, appliance):
    # The premise of --clobber.  If this ever stops failing, deleting first has
    # become unnecessary and the flag is doing pointless work.
    run_publish(snapshot, appliance)
    client = Nexus(Credentials(appliance.url, appliance.state.user,
                               appliance.state.secret))
    with pytest.raises(NexusError, match="updating assets"):
        client.upload(repo_name_for(REPO, SNAP_ID), "Packages/foo-1.0-1.x86_64.rpm",
                      snapshot.path / "Packages" / "foo-1.0-1.x86_64.rpm")


def test_clobber_replaces_every_file(snapshot, appliance):
    run_publish(snapshot, appliance)
    name = repo_name_for(REPO, SNAP_ID)
    before = len(appliance.state.paths(name))

    assert run_publish(snapshot, appliance, clobber=True) == EX_OK
    assert len(appliance.state.paths(name)) == before
    deletes = [r for r in appliance.state.requests if r[0] == "DELETE"]
    assert len(deletes) == before


def test_clobber_fixes_wrong_content(snapshot, appliance):
    # What the flag is for: Nexus holds something that is not what the snapshot
    # says.  An ordinary re-run would skip it forever, since the path is present.
    name = repo_name_for(REPO, SNAP_ID)
    run_publish(snapshot, appliance)
    appliance.state.assets[name]["Packages/foo-1.0-1.x86_64.rpm"] = b"truncated"

    assert run_publish(snapshot, appliance) == EX_OK          # no-op, as designed
    assert appliance.state.assets[name]["Packages/foo-1.0-1.x86_64.rpm"] == b"truncated"

    assert run_publish(snapshot, appliance, clobber=True) == EX_OK
    assert appliance.state.assets[name]["Packages/foo-1.0-1.x86_64.rpm"] == (
        snapshot.path / "Packages" / "foo-1.0-1.x86_64.rpm"
    ).read_bytes()


def test_clobber_on_a_new_repository_deletes_nothing(snapshot, appliance):
    assert run_publish(snapshot, appliance, clobber=True) == EX_OK
    assert [r for r in appliance.state.requests if r[0] == "DELETE"] == []


def test_clobber_still_leaves_strangers_alone(snapshot, appliance):
    name = repo_name_for(REPO, SNAP_ID)
    appliance.state.add_repository(name)
    appliance.state.assets[name]["Packages/stranger.rpm"] = b"x"
    run_publish(snapshot, appliance, clobber=True)
    assert "Packages/stranger.rpm" in appliance.state.paths(name)


def test_clobber_resumes_too(snapshot, appliance):
    # A --clobber run that dies partway must itself be re-runnable.
    appliance.state.fail_upload_number = 2
    with pytest.raises(PublishError):
        run_publish(snapshot, appliance, clobber=True)
    appliance.state.fail_upload_number = 0
    assert run_publish(snapshot, appliance, clobber=True) == EX_OK
    assert len(appliance.state.paths(repo_name_for(REPO, SNAP_ID))) == 6


def test_dry_run_reports_what_clobber_would_replace(snapshot, appliance, capsys):
    run_publish(snapshot, appliance)
    capsys.readouterr()
    run_publish(snapshot, appliance, clobber=True, dry_run=True)
    out = capsys.readouterr().out
    assert "upload:   6" in out
    assert "replace:  6 existing asset(s) removed first" in out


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
