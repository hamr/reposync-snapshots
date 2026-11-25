"""Snapshot identity, the .meta contract, and the package inventory.

These cover what tests/smoke.sh can only reach through a full CLI invocation --
ordering across the sequence field, run.env's last-wins rule, abspath's handling of
paths that do not exist yet.  Being able to test them directly is most of the reason
the port happened.

    pytest
"""

import os

import pytest

from reposync_snapshot.snapshot import (
    STATUS_ABSENT,
    STATUS_COMPLETE,
    Snapshot,
    abspath,
    count_rpms,
    is_snap_id,
    newer_id,
    newest_complete,
    next_seq,
    snapshot_ids,
    status_of,
    write_rpm_list,
)


@pytest.fixture
def repodir(tmp_path):
    """A snapshots/<repoid>/ directory, empty."""
    path = tmp_path / "repo"
    path.mkdir()
    return path


@pytest.fixture
def make_snapshot(repodir):
    def _make(snap_id, status=STATUS_COMPLETE):
        path = repodir / snap_id
        (path / ".meta").mkdir(parents=True)
        (path / ".meta" / "status").write_text(status + "\n")
        return path
    return _make


#-- snapshot ids --------------------------------------------------------------


@pytest.mark.parametrize("value", ["2026-11-20.0", "2026-11-20.137"])
def test_is_snap_id_accepts_canonical_form(value):
    assert is_snap_id(value)


@pytest.mark.parametrize("value", [
    "2026-11-20", "2026-11-20.", "26-11-20.0", "2026-11-20.0.1",
    "latest", "", "2026-11-20.a", " 2026-11-20.0",
])
def test_is_snap_id_rejects_near_misses(value):
    assert not is_snap_id(value)


def test_sequence_orders_numerically_not_lexically():
    # The bug this guards: "10" < "2" as text, so a tenth snapshot would look older
    # than the second and never be chosen as a seed.
    assert newer_id("2026-11-20.10", "2026-11-20.2")
    assert not newer_id("2026-11-20.2", "2026-11-20.10")


def test_date_orders_before_sequence():
    assert newer_id("2026-11-21.0", "2026-11-20.99")


def test_snapshot_ids_sorted_oldest_first(make_snapshot, repodir):
    for snap_id in ["2026-11-20.2", "2026-11-19.0", "2026-11-20.10", "2026-11-20.1"]:
        make_snapshot(snap_id)
    assert snapshot_ids(repodir) == [
        "2026-11-19.0", "2026-11-20.1", "2026-11-20.2", "2026-11-20.10",
    ]


def test_snapshot_ids_ignores_symlinks_files_and_foreign_names(make_snapshot, repodir):
    make_snapshot("2026-11-20.0")
    (repodir / "notasnapshot").mkdir()
    (repodir / ".lock").write_text("")
    os.symlink("2026-11-20.0", repodir / "latest")
    assert snapshot_ids(repodir) == ["2026-11-20.0"]


def test_snapshot_ids_missing_directory_is_empty(repodir):
    assert snapshot_ids(repodir / "nope") == []


#-- sequencing ----------------------------------------------------------------


def test_next_seq_is_max_plus_one_not_count(make_snapshot, repodir):
    # max+1 rather than len() is what stops a pruned number being reused.
    make_snapshot("2026-11-20.0")
    make_snapshot("2026-11-20.7")
    assert next_seq(repodir, "2026-11-20") == 8


def test_next_seq_ignores_other_dates(make_snapshot, repodir):
    make_snapshot("2026-11-19.9")
    assert next_seq(repodir, "2026-11-20") == 0


def test_next_seq_restarts_at_zero_when_the_date_is_fully_pruned(repodir):
    # Documented limitation, pinned so a change to it is deliberate.
    assert next_seq(repodir, "2026-11-20") == 0


#-- seed selection ------------------------------------------------------------


def test_newest_complete_skips_incomplete(make_snapshot, repodir):
    make_snapshot("2026-11-20.0", STATUS_COMPLETE)
    make_snapshot("2026-11-20.1", "failed")
    make_snapshot("2026-11-20.2", "in_progress")
    assert newest_complete(repodir) == "2026-11-20.0"


def test_newest_complete_excludes_the_snapshot_being_built(make_snapshot, repodir):
    make_snapshot("2026-11-20.0")
    make_snapshot("2026-11-20.1")
    assert newest_complete(repodir, exclude="2026-11-20.1") == "2026-11-20.0"


def test_newest_complete_none_when_nothing_qualifies(make_snapshot, repodir):
    make_snapshot("2026-11-20.0", "failed")
    assert newest_complete(repodir) is None


#-- status --------------------------------------------------------------------


def test_status_absent_without_a_status_file(repodir):
    assert status_of(repodir / "nothing") == STATUS_ABSENT


def test_status_strips_whitespace(make_snapshot):
    path = make_snapshot("2026-11-20.0")
    (path / ".meta" / "status").write_text("  complete \n\n")
    assert status_of(path) == STATUS_COMPLETE


#-- run.env -------------------------------------------------------------------


@pytest.fixture
def snap(make_snapshot, repodir):
    make_snapshot("2026-11-20.0")
    return Snapshot(repodir, "2026-11-20.0", "repo")


def test_run_env_last_value_wins(snap):
    # An append-only journal: 'stage' is written repeatedly and the final value is
    # what a failure report must show.
    snap.env_put("stage", "seed")
    snap.env_put("stage", "reposync")
    assert snap.env_get("stage") == "reposync"


def test_run_env_missing_key_is_empty(snap):
    snap.env_put("a", "1")
    assert snap.env_get("nope") == ""


def test_run_env_missing_file_is_empty(snap):
    assert snap.env_get("anything") == ""


def test_run_env_newlines_collapse_so_one_key_stays_one_line(snap):
    snap.env_put("argv", "a\nb\nc")
    assert snap.env_get("argv") == "a b c"
    assert len(snap.run_env.read_text().splitlines()) == 1


def test_run_env_values_containing_equals_survive(snap):
    snap.env_put("argv", "prog --repoid=x --arch=y")
    assert snap.env_get("argv") == "prog --repoid=x --arch=y"


#-- abspath -------------------------------------------------------------------


@pytest.fixture
def at_tmp(tmp_path, monkeypatch):
    """cwd and $PWD both inside a realpath'd tmp dir.

    realpath because macOS puts temporary directories under a symlinked /var, and
    these assertions compare whole paths.
    """
    base = os.path.realpath(tmp_path)
    monkeypatch.chdir(base)
    monkeypatch.setenv("PWD", base)
    return base


def test_abspath_relative_resolves_against_cwd(at_tmp):
    assert abspath(".") == at_tmp
    assert abspath("sub") == f"{at_tmp}/sub"


def test_abspath_handles_a_tail_that_does_not_exist_yet(at_tmp):
    assert abspath("a/b/c") == f"{at_tmp}/a/b/c"


def test_abspath_collapses_dot_dot(at_tmp):
    os.mkdir(os.path.join(at_tmp, "here"))
    assert abspath("here/../there") == f"{at_tmp}/there"


def test_abspath_drops_trailing_slashes(at_tmp):
    assert abspath(f"{at_tmp}/x/") == f"{at_tmp}/x"


def test_abspath_root_survives(at_tmp):
    assert abspath("/") == "/"


def test_abspath_preserves_a_symlinked_ancestor(at_tmp, monkeypatch):
    # The shell's `cd … && pwd` is logical, so a symlinked parent stays in the
    # reported path.  realpath here would report the target and diverge -- this is
    # the step-2 bug, pinned.
    real = os.path.join(at_tmp, "real")
    link = os.path.join(at_tmp, "link")
    os.mkdir(real)
    os.symlink(real, link)
    monkeypatch.chdir(link)
    monkeypatch.setenv("PWD", link)
    assert abspath("inside") == f"{link}/inside"


#-- inventory -----------------------------------------------------------------


@pytest.fixture
def populated(make_snapshot):
    path = make_snapshot("2026-11-20.0")
    (path / "Packages").mkdir()
    for name in ["zeta.rpm", "Alpha.rpm", "_under.rpm", "beta.rpm"]:
        (path / "Packages" / name).write_text("x")
    (path / "sub" / "deep").mkdir(parents=True)
    (path / "sub" / "deep" / "nested.rpm").write_text("x")
    (path / "notanrpm.txt").write_text("x")
    (path / ".meta" / "ignored.rpm").write_text("x")
    return path


def test_count_rpms_excludes_meta_and_non_rpms(populated):
    assert count_rpms(populated) == 5


def test_rpm_list_is_ascii_ordered_so_it_diffs_across_hosts(populated):
    # Uppercase, then underscore, then lowercase -- what `LC_ALL=C sort` gives, and
    # what a locale-aware sort(1) would interleave differently.  This pins the
    # resulting order; it does not distinguish sorting on bytes from sorting on str,
    # which agree for anything decodable.
    write_rpm_list(populated)
    assert (populated / ".meta" / "rpms.list").read_text().splitlines() == [
        "Packages/Alpha.rpm",
        "Packages/_under.rpm",
        "Packages/beta.rpm",
        "Packages/zeta.rpm",
        "sub/deep/nested.rpm",
    ]


def test_write_rpm_list_returns_the_count_it_wrote(populated):
    assert write_rpm_list(populated) == 5
