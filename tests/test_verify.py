"""Unit tests for seed verification and mutation detection.

The integration suite proves these work through a whole sync.  These pin the
decisions inside them -- particularly that a changed checksum *type* is not treated
as a changed checksum, which if it were would unlink an entire tree the first time
upstream moved from sha256 to sha512.

    python3 -m unittest discover -s tests -t .
"""

import gzip
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from reposync_snapshot.verify import (
    MUTATED_LIST,
    SEED_STATE,
    check_seed_mutation,
    dnf_repodata,
    load_primary,
    primary_diff,
    primary_in,
    record_seed_state,
    repomd_revision,
)

NS = "http://linux.duke.edu/metadata/common"


def primary_xml(packages, namespaced=True):
    """packages: [(location, checksum_type, checksum)]"""
    opening = f'<metadata xmlns="{NS}">' if namespaced else "<metadata>"
    body = "".join(
        f'<package type="rpm"><location href="{loc}"/>'
        f'<checksum type="{ctype}" pkgid="YES">{csum}</checksum></package>'
        for loc, ctype, csum in packages
    )
    return f"{opening}{body}</metadata>\n"


class TempTree(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def write_primary(self, name, packages, gz=False, namespaced=True):
        path = self.root / name
        data = primary_xml(packages, namespaced).encode()
        if gz:
            with gzip.open(path, "wb") as fh:
                fh.write(data)
        else:
            path.write_bytes(data)
        return path


class TestLoadPrimary(TempTree):
    def test_reads_gzip_and_plain_identically(self):
        packages = [("Packages/a.rpm", "sha256", "aaa")]
        plain = load_primary(self.write_primary("p.xml", packages))
        gzipped = load_primary(self.write_primary("p.xml.gz", packages, gz=True))
        self.assertEqual(plain, gzipped)
        self.assertEqual(plain, {"Packages/a.rpm": ("sha256", "aaa")})

    def test_namespace_is_ignored(self):
        with_ns = load_primary(
            self.write_primary("a.xml", [("x.rpm", "sha256", "s")], namespaced=True)
        )
        without = load_primary(
            self.write_primary("b.xml", [("x.rpm", "sha256", "s")], namespaced=False)
        )
        self.assertEqual(with_ns, without)


class TestPrimaryDiff(TempTree):
    def diff(self, seed_pkgs, current_pkgs):
        return primary_diff(
            self.write_primary("seed.xml", seed_pkgs),
            self.write_primary("cur.xml", current_pkgs),
        )

    def test_changed_checksum_is_reported(self):
        result = self.diff(
            [("Packages/a.rpm", "sha256", "old")],
            [("Packages/a.rpm", "sha256", "new")],
        )
        self.assertEqual(result.changed, ["Packages/a.rpm"])
        self.assertEqual(result.incomparable, 0)

    def test_identical_checksum_is_not_reported(self):
        result = self.diff(
            [("Packages/a.rpm", "sha256", "same")],
            [("Packages/a.rpm", "sha256", "same")],
        )
        self.assertEqual(result.changed, [])

    def test_changed_type_counts_as_incomparable_not_changed(self):
        # The guard that matters: reporting these as changed would unlink the whole
        # tree the first time upstream switched hash algorithms.
        result = self.diff(
            [("Packages/a.rpm", "sha256", "abc")],
            [("Packages/a.rpm", "sha512", "abc")],
        )
        self.assertEqual(result.changed, [])
        self.assertEqual(result.incomparable, 1)

    def test_package_gone_upstream_is_left_for_delete(self):
        result = self.diff([("Packages/gone.rpm", "sha256", "g")], [])
        self.assertEqual(result.changed, [])

    def test_package_new_upstream_is_not_our_concern(self):
        result = self.diff([], [("Packages/new.rpm", "sha256", "n")])
        self.assertEqual(result.changed, [])


class TestRepomdRevision(TempTree):
    def revision(self, text):
        path = self.root / "repomd.xml"
        path.write_text(text)
        return repomd_revision(path)

    def test_single_line(self):
        self.assertEqual(self.revision("<repomd><revision>17</revision></repomd>\n"), "17")

    def test_multi_line(self):
        self.assertEqual(
            self.revision("<repomd>\n  <revision>18</revision>\n</repomd>\n"), "18"
        )

    def test_two_on_one_line_takes_the_last(self):
        # Matches `sed 's:.*<revision>\(.*\)</revision>.*:\1:p'`, whose leading .* is
        # greedy.  Pathological, but pinned so the port stays faithful.
        self.assertEqual(
            self.revision("<revision>A</revision><revision>B</revision>\n"), "B"
        )

    def test_absent_and_missing_are_empty(self):
        self.assertEqual(self.revision("<repomd></repomd>\n"), "")
        self.assertEqual(repomd_revision(self.root / "nope.xml"), "")


class TestLocators(TempTree):
    def test_primary_in_finds_either_naming(self):
        (self.root / "a").mkdir()
        (self.root / "a" / "abc-primary.xml.gz").write_text("")
        self.assertEqual(
            primary_in(self.root / "a"), self.root / "a" / "abc-primary.xml.gz"
        )

    def test_primary_in_returns_none_when_absent(self):
        (self.root / "b").mkdir()
        (self.root / "b" / "repomd.xml").write_text("")
        self.assertIsNone(primary_in(self.root / "b"))

    def test_dnf_repodata_globs_the_hash_suffix(self):
        target = self.root / "myrepo-a1b2c3" / "repodata"
        target.mkdir(parents=True)
        self.assertEqual(dnf_repodata(str(self.root), "myrepo"), target)

    def test_dnf_repodata_falls_back_to_the_exact_name(self):
        target = self.root / "plainrepo" / "repodata"
        target.mkdir(parents=True)
        self.assertEqual(dnf_repodata(str(self.root), "plainrepo"), target)

    def test_dnf_repodata_none_when_unknown_or_unset(self):
        self.assertIsNone(dnf_repodata(str(self.root), "nosuch"))
        self.assertIsNone(dnf_repodata(None, "myrepo"))


class TestMutationDetection(TempTree):
    def setUp(self):
        super().setUp()
        self.seed = self.root / "seed" / "Packages"
        self.snap = self.root / "snap"
        self.seed.mkdir(parents=True)
        (self.snap / ".meta").mkdir(parents=True)
        (self.snap / "Packages").mkdir()
        for name, data in [("clobber.rpm", "original"), ("safe.rpm", "safe"),
                           ("gone.rpm", "gone"), ("keep.rpm", "keep")]:
            src = self.seed / name
            src.write_text(data)
            os.link(src, self.snap / "Packages" / name)   # what cp -al produces
        record_seed_state(self.snap)

    def test_detects_a_rewrite_through_the_shared_inode(self):
        # Exactly what librepo's O_TRUNC does to a seeded hardlink.
        (self.snap / "Packages" / "clobber.rpm").write_text("rewritten in place")
        mutated = check_seed_mutation(self.snap)
        self.assertEqual([Path(p).name for p in mutated], ["clobber.rpm"])
        # and the seed really was changed -- the hazard, not just the bookkeeping
        self.assertEqual((self.seed / "clobber.rpm").read_text(), "rewritten in place")

    def test_ignores_a_replacement_that_got_a_fresh_inode(self):
        path = self.snap / "Packages" / "safe.rpm"
        path.unlink()
        path.write_text("freshly downloaded")
        self.assertEqual(check_seed_mutation(self.snap), [])
        self.assertEqual((self.seed / "safe.rpm").read_text(), "safe")

    def test_ignores_a_file_delete_removed(self):
        (self.snap / "Packages" / "gone.rpm").unlink()
        self.assertEqual(check_seed_mutation(self.snap), [])

    def test_unshared_files_are_never_recorded(self):
        (self.snap / "Packages" / "solo.rpm").write_text("nlink 1")
        record_seed_state(self.snap)
        recorded = (self.snap / ".meta" / SEED_STATE).read_text()
        self.assertNotIn("solo.rpm", recorded)
        self.assertIn("clobber.rpm", recorded)

    def test_state_file_is_consumed_and_clean_runs_leave_no_list(self):
        (self.snap / ".meta" / MUTATED_LIST).write_text("stale\n")
        self.assertEqual(check_seed_mutation(self.snap), [])
        self.assertFalse((self.snap / ".meta" / SEED_STATE).exists())
        self.assertFalse((self.snap / ".meta" / MUTATED_LIST).exists())

    def test_evidence_file_lists_affected_paths(self):
        (self.snap / "Packages" / "clobber.rpm").write_text("x")
        check_seed_mutation(self.snap)
        listed = (self.snap / ".meta" / MUTATED_LIST).read_text()
        self.assertIn("clobber.rpm", listed)


if __name__ == "__main__":
    unittest.main()
