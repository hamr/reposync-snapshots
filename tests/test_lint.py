"""The lint checks, one defect at a time.

Each test builds a tree with exactly one thing wrong and asserts that one finding,
so a failure says which check broke rather than that something did.

    pytest
"""

import os
import stat

import pytest

import reposync_snapshot
from reposync_snapshot import lint, ownership
from reposync_snapshot.lint import cheap_findings, deep_findings, human, render
from reposync_snapshot.snapshot import Snapshot, newest_complete, write_rpm_list

REPO = "sdr-basesystem"


@pytest.fixture(autouse=True)
def group_is_ours(monkeypatch):
    """Point GROUP at the invoking user's own, so ownership checks pass by default."""
    import grp
    name = grp.getgrgid(os.getgid()).gr_name
    monkeypatch.setattr(reposync_snapshot, "GROUP", name)
    monkeypatch.setattr(ownership, "GROUP", name)
    monkeypatch.setattr(lint, "GROUP", name)
    return name


@pytest.fixture
def repodir(tmp_path):
    path = tmp_path / "snapshots" / REPO
    path.mkdir(parents=True)
    os.chmod(path, os.stat(path).st_mode | stat.S_IWGRP)
    return path


@pytest.fixture
def snapshot(repodir):
    """Make a snapshot that lints clean, so tests can break exactly one thing."""
    def _make(snap_id, status="complete"):
        snap = Snapshot(repodir, snap_id, REPO)
        (snap.path / ".meta").mkdir(parents=True)
        (snap.path / "Packages").mkdir()
        (snap.path / "Packages" / "a.rpm").write_text("pkg")
        (snap.path / "repodata").mkdir()
        (snap.path / "repodata" / "repomd.xml").write_text("<repomd/>")
        write_rpm_list(snap.path)
        snap.set_status(status)
        for root, dirs, files in os.walk(snap.path):
            for name in dirs + files:
                target = os.path.join(root, name)
                os.chmod(target, os.stat(target).st_mode | stat.S_IWGRP)
        os.chmod(snap.path, os.stat(snap.path).st_mode | stat.S_IWGRP)
        return snap
    return _make


def problems(findings):
    return {(f.subject, f.problem) for f in findings}


def subjects(findings):
    return {f.subject for f in findings}


#-- a clean tree --------------------------------------------------------------


def test_a_clean_tree_has_no_findings(repodir, snapshot):
    snapshot("2026-11-20.0")
    os.symlink("2026-11-20.0", repodir / "latest")
    assert deep_findings(repodir, REPO) == []


def test_an_empty_repo_directory_has_no_findings(repodir):
    assert deep_findings(repodir, REPO) == []


#-- incomplete snapshots ------------------------------------------------------


@pytest.mark.parametrize("state", ["failed", "in_progress"])
def test_an_incomplete_snapshot_is_reported(repodir, snapshot, state):
    snapshot("2026-11-20.0", status=state)
    found = cheap_findings(repodir, REPO)
    assert ("2026-11-20.0", state) in problems(found)


def test_an_incomplete_snapshot_reports_the_disk_it_holds(repodir, snapshot):
    # The point of the whole feature: a prune will not remove it, so retention
    # can appear to work and silently not.
    snapshot("2026-11-20.0", status="in_progress")
    held = [f.bytes_held for f in deep_findings(repodir, REPO)
            if f.subject == "2026-11-20.0"]
    assert held and held[0] > 0


def test_the_snapshot_being_built_is_skipped(repodir, snapshot):
    # Otherwise every --retry would report the thing it is fixing.
    snapshot("2026-11-20.0", status="in_progress")
    assert "2026-11-20.0" in subjects(cheap_findings(repodir, REPO))
    assert "2026-11-20.0" not in subjects(
        cheap_findings(repodir, REPO, skip="2026-11-20.0")
    )


def test_an_incomplete_snapshot_is_never_chosen_as_a_seed(repodir, snapshot):
    # The assumption the whole feature rests on: what the lint reports is inert.
    snapshot("2026-11-19.0", status="complete")
    snapshot("2026-11-20.0", status="in_progress")
    snapshot("2026-11-20.1", status="failed")
    assert newest_complete(repodir) == "2026-11-19.0"


#-- latest --------------------------------------------------------------------


def test_a_dangling_latest_is_reported(repodir, snapshot):
    snapshot("2026-11-20.0")
    os.symlink("2026-11-17.0", repodir / "latest")
    found = cheap_findings(repodir, REPO)
    assert ("latest", "dangles: 2026-11-17.0 does not exist") in problems(found)


def test_a_latest_pointing_at_an_incomplete_snapshot_is_reported(repodir, snapshot):
    snapshot("2026-11-20.0", status="failed")
    os.symlink("2026-11-20.0", repodir / "latest")
    found = cheap_findings(repodir, REPO)
    assert ("latest", "points at 2026-11-20.0, which is failed") in problems(found)


def test_a_missing_latest_is_reported_when_snapshots_exist(repodir, snapshot):
    snapshot("2026-11-20.0")
    found = cheap_findings(repodir, REPO)
    assert ("latest", "missing, though snapshots exist") in problems(found)


def test_a_missing_latest_is_fine_with_no_snapshots(repodir):
    assert cheap_findings(repodir, REPO) == []


#-- leftovers from an interrupted run -----------------------------------------


def test_a_stray_linkprobe_is_reported(repodir, snapshot):
    snapshot("2026-11-20.0")
    os.symlink("2026-11-20.0", repodir / "latest")
    (repodir / ".linkprobe.4821").write_text("")
    assert ".linkprobe.4821" in subjects(cheap_findings(repodir, REPO))


def test_a_stray_latest_tmp_is_reported(repodir, snapshot):
    snapshot("2026-11-20.0")
    os.symlink("2026-11-20.0", repodir / "latest")
    (repodir / ".latest.tmp").write_text("")
    assert ".latest.tmp" in subjects(cheap_findings(repodir, REPO))


def test_an_unexpected_directory_is_reported(repodir, snapshot):
    snapshot("2026-11-20.0")
    os.symlink("2026-11-20.0", repodir / "latest")
    (repodir / "notasnapshot").mkdir()
    assert "notasnapshot" in subjects(cheap_findings(repodir, REPO))


def test_a_leftover_seedstate_is_reported(repodir, snapshot):
    snap = snapshot("2026-11-20.0")
    os.symlink("2026-11-20.0", repodir / "latest")
    (snap.meta / lint.SEED_STATE).write_text("")
    os.chmod(snap.meta / lint.SEED_STATE, 0o664)   # else it also trips ownership
    found = [f for f in deep_findings(repodir, REPO) if "leftover" in f.problem]
    assert len(found) == 1


def test_a_seed_mutated_list_is_reported(repodir, snapshot):
    snap = snapshot("2026-11-20.0")
    os.symlink("2026-11-20.0", repodir / "latest")
    (snap.meta / lint.MUTATED_LIST).write_text("Packages/a.rpm\n")
    os.chmod(snap.meta / lint.MUTATED_LIST, 0o664)
    found = [f for f in deep_findings(repodir, REPO) if "written through" in f.problem]
    assert len(found) == 1


#-- content ---------------------------------------------------------------------


def test_a_tree_that_no_longer_matches_rpms_list_is_reported(repodir, snapshot):
    snap = snapshot("2026-11-20.0")
    os.symlink("2026-11-20.0", repodir / "latest")
    (snap.path / "Packages" / "a.rpm").unlink()
    found = [f for f in deep_findings(repodir, REPO)
             if "no longer matches" in f.problem]
    assert len(found) == 1
    assert "1 missing" in found[0].problem


def test_a_missing_repodata_is_reported(repodir, snapshot):
    snap = snapshot("2026-11-20.0")
    os.symlink("2026-11-20.0", repodir / "latest")
    (snap.path / "repodata" / "repomd.xml").unlink()
    (snap.path / "repodata").rmdir()
    found = [f for f in deep_findings(repodir, REPO) if "repodata" in f.problem]
    assert len(found) == 1


def test_content_checks_are_skipped_for_incomplete_snapshots(repodir, snapshot):
    # An incomplete snapshot has not finished being built, so its tree not
    # matching an rpms.list it never wrote is expected, not a finding.
    snap = snapshot("2026-11-20.0", status="in_progress")
    os.symlink("2026-11-20.0", repodir / "latest")
    (snap.path / "Packages" / "a.rpm").unlink()
    assert not [f for f in deep_findings(repodir, REPO)
                if "no longer matches" in f.problem]


#-- ownership -------------------------------------------------------------------


def test_a_non_group_writable_file_is_reported(repodir, snapshot):
    snap = snapshot("2026-11-20.0")
    os.symlink("2026-11-20.0", repodir / "latest")
    os.chmod(snap.path / "Packages" / "a.rpm", 0o644)
    found = [f for f in deep_findings(repodir, REPO)
             if "group-writable" in f.problem]
    assert len(found) == 1
    # relative to the snapshot, since the subject column already names it
    assert found[0].problem.endswith("Packages/a.rpm")
    assert str(repodir) not in found[0].problem


def test_ownership_is_not_checked_cheaply(repodir, snapshot):
    # It walks the tree, so the sync must not pay for it on every run.
    snap = snapshot("2026-11-20.0")
    os.symlink("2026-11-20.0", repodir / "latest")
    os.chmod(snap.path / "Packages" / "a.rpm", 0o644)
    assert cheap_findings(repodir, REPO) == []


#-- reporting --------------------------------------------------------------------


def test_render_groups_snapshots_before_other_subjects(repodir, snapshot):
    snapshot("2026-11-20.0", status="failed")
    (repodir / ".linkprobe.1").write_text("")
    out = render(deep_findings(repodir, REPO), [REPO])
    assert out.index("2026-11-20.0") < out.index(".linkprobe.1")


def test_render_says_how_many_were_clean(repodir, snapshot):
    snapshot("2026-11-20.0")
    os.symlink("2026-11-20.0", repodir / "latest")
    out = render([], [REPO, "other"])
    assert "2 repositories checked, 2 clean" in out


def test_render_offers_remediation_only_when_there_is_something_to_fix(
    repodir, snapshot
):
    snapshot("2026-11-20.0", status="failed")
    assert "Nothing here has been changed" in render(deep_findings(repodir, REPO), [REPO])
    assert "Nothing here has been changed" not in render([], [REPO])


@pytest.mark.parametrize("count,expected", [
    (0, "0B"), (512, "512B"), (2048, "2.0K"), (5 * 1024**3, "5.0G"),
])
def test_human_sizes(count, expected):
    assert human(count) == expected
