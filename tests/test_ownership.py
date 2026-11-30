"""The ownership checks.

Run unprivileged: GROUP is forced to one the invoking user is already in, the same
trick tests/smoke.sh uses, so there is nothing to set up on the host.

    pytest
"""

import grp
import os
import stat

import pytest

import reposync_snapshot
from reposync_snapshot import ownership

PRIMARY_GROUP = grp.getgrgid(os.getgid()).gr_name


def second_group():
    """A group the user belongs to that is not their primary, if there is one."""
    for gid in os.getgroups():
        try:
            name = grp.getgrgid(gid).gr_name
        except KeyError:
            continue
        if name != PRIMARY_GROUP:
            return name
    return None


needs_two_groups = pytest.mark.skipif(
    second_group() is None, reason="needs a second group the test user belongs to"
)


@pytest.fixture(autouse=True)
def group_is_ours(monkeypatch):
    """Point GROUP at the invoking user's own group for the duration."""
    monkeypatch.setattr(reposync_snapshot, "GROUP", PRIMARY_GROUP)
    monkeypatch.setattr(ownership, "GROUP", PRIMARY_GROUP)
    return PRIMARY_GROUP


#-- ensure_owned --------------------------------------------------------------


def test_ensure_owned_creates_setgid_and_group_writable(tmp_path):
    target = tmp_path / "made"
    ownership.ensure_owned(target)
    mode = os.stat(target).st_mode
    assert mode & stat.S_ISGID, "setgid is what makes children inherit the group"
    assert mode & stat.S_IWGRP
    assert grp.getgrgid(os.stat(target).st_gid).gr_name == PRIMARY_GROUP


def test_ensure_owned_leaves_an_existing_directory_alone(tmp_path):
    target = tmp_path / "pre"
    target.mkdir()
    os.chmod(target, 0o700)
    ownership.ensure_owned(target)
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o700


def test_ensure_owned_creates_intermediate_parents(tmp_path):
    ownership.ensure_owned(tmp_path / "a" / "b" / "c")
    assert (tmp_path / "a" / "b" / "c").is_dir()


#-- the walker ----------------------------------------------------------------


@pytest.fixture
def walkable(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "file").write_text("x")
    (tmp_path / "top").write_text("x")
    return tmp_path


def test_walk_yields_the_root_first(walkable):
    first, _ = next(iter(ownership.walk_xdev(walkable)))
    assert first == walkable


def test_walk_maxdepth_zero_yields_only_the_root(walkable):
    assert [p for p, _ in ownership.walk_xdev(walkable, maxdepth=0)] == [walkable]


def test_walk_recursive_reaches_nested_files(walkable):
    assert "file" in {p.name for p, _ in ownership.walk_xdev(walkable)}


def test_walk_does_not_follow_symlinked_directories(walkable):
    # find's default -P lists the link but does not descend through it.
    (walkable / "target").mkdir()
    (walkable / "target" / "hidden").write_text("x")
    os.symlink(walkable / "target", walkable / "link")
    found = [str(p) for p, _ in ownership.walk_xdev(walkable)]
    assert str(walkable / "link") in found
    assert str(walkable / "link" / "hidden") not in found


def test_walk_missing_directory_yields_nothing(tmp_path):
    assert list(ownership.walk_xdev(tmp_path / "nope")) == []


#-- check_ownership -----------------------------------------------------------


@pytest.fixture
def tree(tmp_path):
    path = tmp_path / "tree"
    path.mkdir()
    (path / "pkg.rpm").write_text("x")
    for target in [path, path / "pkg.rpm"]:
        os.chmod(target, os.stat(target).st_mode | stat.S_IWGRP)
    return path


def test_check_ownership_passes_on_a_correct_tree(tree):
    ownership.check_ownership(tree, "tree")        # must not raise


def test_check_ownership_rejects_a_file_not_group_writable(tree):
    os.chmod(tree / "pkg.rpm", 0o644)
    with pytest.raises(ownership.OwnershipError) as caught:
        ownership.check_ownership(tree, "seed snapshot X")
    assert "not group-writable" in caught.value.lines[0]
    assert "seed snapshot X" in caught.value.lines[0]
    assert caught.value.help_target == tree


def test_check_ownership_depth_zero_ignores_a_bad_child(tree):
    os.chmod(tree / "pkg.rpm", 0o644)
    ownership.check_ownership(tree, "repo dir", 0)  # must not raise


@needs_two_groups
def test_check_ownership_rejects_a_wrong_group(tree):
    os.chown(tree / "pkg.rpm", -1, grp.getgrnam(second_group()).gr_gid)
    with pytest.raises(ownership.OwnershipError) as caught:
        ownership.check_ownership(tree, "seed snapshot X")
    assert f"not in group '{PRIMARY_GROUP}'" in caught.value.lines[0]


#-- normalising what a run just built ------------------------------------------


@pytest.fixture
def built(tmp_path):
    """A snapshot as dnf might leave it: directories 0755, files 0644."""
    snap = tmp_path / "2026-11-20.0"
    (snap / "Packages").mkdir(parents=True)
    (snap / "Packages" / "new.rpm").write_text("downloaded")
    os.chmod(snap / "Packages" / "new.rpm", 0o644)
    os.chmod(snap / "Packages", 0o755)
    os.chmod(snap, 0o755)
    return snap


def test_directories_get_group_write_and_setgid(built):
    ownership.normalise_modes(built)
    for path in [built, built / "Packages"]:
        mode = os.stat(path).st_mode
        assert mode & stat.S_IWGRP, path
        assert mode & stat.S_ISGID, path


def test_downloaded_files_get_group_write(built):
    ownership.normalise_modes(built)
    assert os.stat(built / "Packages" / "new.rpm").st_mode & stat.S_IWGRP


def test_a_seeded_file_is_left_alone(built, tmp_path):
    # The guard that matters.  A seeded file shares its inode with the previous
    # snapshot, so changing its mode would change that snapshot too.
    seed = tmp_path / "seed"
    seed.mkdir()
    original = seed / "seeded.rpm"
    original.write_text("from the seed")
    os.chmod(original, 0o644)
    os.link(original, built / "Packages" / "seeded.rpm")

    ownership.normalise_modes(built)

    assert stat.S_IMODE(os.stat(original).st_mode) == 0o644
    assert stat.S_IMODE(os.stat(built / "Packages" / "seeded.rpm").st_mode) == 0o644


def test_symlinks_are_not_touched(built):
    os.symlink("Packages/new.rpm", built / "link")
    before = os.lstat(built / "link").st_mode
    ownership.normalise_modes(built)
    assert os.lstat(built / "link").st_mode == before


def test_it_reports_how_many_it_changed(built):
    # root, Packages, and the one downloaded file
    assert ownership.normalise_modes(built) == 3


def test_it_is_idempotent(built):
    ownership.normalise_modes(built)
    assert ownership.normalise_modes(built) == 0


def test_an_already_correct_snapshot_is_untouched(tmp_path):
    snap = tmp_path / "2026-11-20.0"
    (snap / "Packages").mkdir(parents=True)
    (snap / "Packages" / "a.rpm").write_text("x")
    os.chmod(snap / "Packages" / "a.rpm", 0o664)
    os.chmod(snap / "Packages", 0o2775)
    os.chmod(snap, 0o2775)
    assert ownership.normalise_modes(snap) == 0


def test_a_normalised_snapshot_passes_the_ownership_check(built):
    # The point of the exercise: the next run must accept it as a seed.
    ownership.normalise_modes(built)
    ownership.check_ownership(built, "seed")        # must not raise


#-- the hardlink probe --------------------------------------------------------


def test_probe_succeeds_and_leaves_nothing_behind(tmp_path):
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "pkg.rpm").write_text("x")
    ownership.check_hardlinkable(seed, tmp_path)
    assert [p for p in os.listdir(tmp_path) if "linkprobe" in p] == []


def test_probe_on_an_empty_seed_proves_nothing_and_passes(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    ownership.check_hardlinkable(empty, tmp_path)


#-- the remediation text ------------------------------------------------------


def test_help_names_the_group_and_target_in_every_command(tmp_path):
    text = ownership.ownership_help(tmp_path)
    assert f"chgrp {PRIMARY_GROUP}" in text
    assert text.count("-xdev") == 4        # three commands plus the explanation
    assert "share inodes between snapshots" in text
