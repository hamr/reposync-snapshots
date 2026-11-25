"""Unit tests for snapshot identity, the .meta contract, and the inventory.

These cover what tests/smoke.sh can only reach through a full CLI invocation --
ordering across the sequence field, run.env's last-wins rule, abspath's handling of
paths that do not exist yet.  Being able to test them directly is most of the reason
the port happened.

    python3 -m unittest discover -s tests -t .
"""

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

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


class TempTree(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def make_snapshot(self, snap_id: str, status: str = STATUS_COMPLETE) -> Path:
        path = self.root / snap_id
        (path / ".meta").mkdir(parents=True)
        (path / ".meta" / "status").write_text(status + "\n")
        return path


class TestSnapId(unittest.TestCase):
    def test_accepts_canonical_form(self):
        self.assertTrue(is_snap_id("2026-11-20.0"))
        self.assertTrue(is_snap_id("2026-11-20.137"))

    def test_rejects_near_misses(self):
        for bad in ["2026-11-20", "2026-11-20.", "26-11-20.0", "2026-11-20.0.1",
                    "latest", "", "2026-11-20.a", " 2026-11-20.0"]:
            with self.subTest(bad=bad):
                self.assertFalse(is_snap_id(bad))

    def test_sequence_orders_numerically_not_lexically(self):
        # The bug this guards: "10" < "2" as text, so a tenth snapshot would be
        # treated as older than the second and never chosen as a seed.
        self.assertTrue(newer_id("2026-11-20.10", "2026-11-20.2"))
        self.assertFalse(newer_id("2026-11-20.2", "2026-11-20.10"))

    def test_date_orders_before_sequence(self):
        self.assertTrue(newer_id("2026-11-21.0", "2026-11-20.99"))


class TestSnapshotIds(TempTree):
    def test_sorted_oldest_first_with_numeric_sequence(self):
        for snap_id in ["2026-11-20.2", "2026-11-19.0", "2026-11-20.10", "2026-11-20.1"]:
            self.make_snapshot(snap_id)
        self.assertEqual(
            snapshot_ids(self.root),
            ["2026-11-19.0", "2026-11-20.1", "2026-11-20.2", "2026-11-20.10"],
        )

    def test_ignores_symlinks_files_and_foreign_names(self):
        self.make_snapshot("2026-11-20.0")
        (self.root / "notasnapshot").mkdir()
        (self.root / ".lock").write_text("")
        os.symlink("2026-11-20.0", self.root / "latest")
        self.assertEqual(snapshot_ids(self.root), ["2026-11-20.0"])

    def test_missing_directory_is_empty_not_an_error(self):
        self.assertEqual(snapshot_ids(self.root / "nope"), [])


class TestNextSeq(TempTree):
    def test_is_max_plus_one_not_count(self):
        # max+1 rather than len() is what stops a pruned number being reused.
        self.make_snapshot("2026-11-20.0")
        self.make_snapshot("2026-11-20.7")
        self.assertEqual(next_seq(self.root, "2026-11-20"), 8)

    def test_ignores_other_dates(self):
        self.make_snapshot("2026-11-19.9")
        self.assertEqual(next_seq(self.root, "2026-11-20"), 0)

    def test_restarts_at_zero_when_the_date_is_fully_pruned(self):
        # Documented limitation, pinned here so a change to it is deliberate.
        self.assertEqual(next_seq(self.root, "2026-11-20"), 0)


class TestNewestComplete(TempTree):
    def test_skips_incomplete_snapshots(self):
        self.make_snapshot("2026-11-20.0", STATUS_COMPLETE)
        self.make_snapshot("2026-11-20.1", "failed")
        self.make_snapshot("2026-11-20.2", "in_progress")
        self.assertEqual(newest_complete(self.root), "2026-11-20.0")

    def test_excludes_the_snapshot_being_built(self):
        self.make_snapshot("2026-11-20.0")
        self.make_snapshot("2026-11-20.1")
        self.assertEqual(
            newest_complete(self.root, exclude="2026-11-20.1"), "2026-11-20.0"
        )

    def test_none_when_nothing_qualifies(self):
        self.make_snapshot("2026-11-20.0", "failed")
        self.assertIsNone(newest_complete(self.root))


class TestStatus(TempTree):
    def test_absent_when_there_is_no_status_file(self):
        self.assertEqual(status_of(self.root / "nothing"), STATUS_ABSENT)

    def test_whitespace_is_stripped(self):
        path = self.make_snapshot("2026-11-20.0")
        (path / ".meta" / "status").write_text("  complete \n\n")
        self.assertEqual(status_of(path), STATUS_COMPLETE)


class TestRunEnv(TempTree):
    def snap(self) -> Snapshot:
        self.make_snapshot("2026-11-20.0")
        return Snapshot(self.root, "2026-11-20.0", "repo")

    def test_last_value_wins(self):
        # run.env is an append-only journal; 'stage' is written repeatedly and the
        # final value is what a failure report must show.
        snap = self.snap()
        snap.env_put("stage", "seed")
        snap.env_put("stage", "reposync")
        self.assertEqual(snap.env_get("stage"), "reposync")

    def test_missing_key_and_missing_file_are_empty(self):
        snap = self.snap()
        self.assertEqual(snap.env_get("nope"), "")
        snap.env_put("a", "1")
        self.assertEqual(snap.env_get("nope"), "")

    def test_newlines_collapse_so_one_key_stays_one_line(self):
        snap = self.snap()
        snap.env_put("argv", "a\nb\nc")
        self.assertEqual(snap.env_get("argv"), "a b c")
        self.assertEqual(len(snap.run_env.read_text().splitlines()), 1)

    def test_values_containing_equals_survive(self):
        snap = self.snap()
        snap.env_put("argv", "prog --repoid=x --arch=y")
        self.assertEqual(snap.env_get("argv"), "prog --repoid=x --arch=y")


class TestAbspath(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        # realpath so comparisons hold on macOS, where /var is a symlink
        self.base = os.path.realpath(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self._cwd = os.getcwd()
        self.addCleanup(os.chdir, self._cwd)
        self._pwd = os.environ.get("PWD")
        self.addCleanup(lambda: os.environ.__setitem__("PWD", self._pwd or ""))
        os.chdir(self.base)
        os.environ["PWD"] = self.base

    def test_relative_resolves_against_cwd(self):
        self.assertEqual(abspath("."), self.base)
        self.assertEqual(abspath("sub"), f"{self.base}/sub")

    def test_handles_a_tail_that_does_not_exist_yet(self):
        self.assertEqual(abspath("a/b/c"), f"{self.base}/a/b/c")

    def test_collapses_dot_dot(self):
        os.mkdir(os.path.join(self.base, "here"))
        self.assertEqual(abspath("here/../there"), f"{self.base}/there")

    def test_trailing_slashes_are_dropped(self):
        self.assertEqual(abspath(f"{self.base}/x/"), f"{self.base}/x")

    def test_root_survives(self):
        self.assertEqual(abspath("/"), "/")

    def test_preserves_a_symlinked_ancestor(self):
        # The shell's `cd … && pwd` is logical, so a symlinked parent stays in the
        # reported path.  realpath here would report the target and diverge.
        real = os.path.join(self.base, "real")
        os.mkdir(real)
        link = os.path.join(self.base, "link")
        os.symlink(real, link)
        os.environ["PWD"] = link
        os.chdir(link)
        self.assertEqual(abspath("inside"), f"{link}/inside")


class TestRpmInventory(TempTree):
    def setUp(self):
        super().setUp()
        self.snap = self.make_snapshot("2026-11-20.0")
        (self.snap / "Packages").mkdir()
        for name in ["zeta.rpm", "Alpha.rpm", "_under.rpm", "beta.rpm"]:
            (self.snap / "Packages" / name).write_text("x")
        (self.snap / "sub" / "deep").mkdir(parents=True)
        (self.snap / "sub" / "deep" / "nested.rpm").write_text("x")
        (self.snap / "notanrpm.txt").write_text("x")
        (self.snap / ".meta" / "ignored.rpm").write_text("x")

    def test_meta_is_excluded_and_non_rpms_ignored(self):
        self.assertEqual(count_rpms(self.snap), 5)

    def test_list_is_ascii_ordered_so_it_diffs_across_hosts(self):
        # Uppercase, then underscore, then lowercase -- what `LC_ALL=C sort` gives,
        # and what a locale-aware sort(1) would interleave differently.  This pins
        # the resulting order; it does not distinguish sorting on bytes from sorting
        # on str, which agree for anything decodable.
        write_rpm_list(self.snap)
        self.assertEqual(
            (self.snap / ".meta" / "rpms.list").read_text().splitlines(),
            [
                "Packages/Alpha.rpm",
                "Packages/_under.rpm",
                "Packages/beta.rpm",
                "Packages/zeta.rpm",
                "sub/deep/nested.rpm",
            ],
        )

    def test_returns_the_count_it_wrote(self):
        self.assertEqual(write_rpm_list(self.snap), 5)


if __name__ == "__main__":
    unittest.main()
