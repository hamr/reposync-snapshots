"""Unit tests for the repos.d scan and dnf.conf reading.

The integration suite checks the refusal end to end.  These pin the parsing rules it
only touches in passing: which lines count as headers, how [main] and comments are
treated, and the first-seen ordering the report depends on.

    python3 -m unittest discover -s tests -t .
"""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from reposync_snapshot.repos import (
    DuplicateRepoIds,
    check_unique_repoids,
    dnf_cachedir,
    scan_repo_ids,
)


class TempTree(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.reposdir = self.root / "dnf" / "repos.d"
        self.reposdir.mkdir(parents=True)
        self.conf = self.root / "dnf" / "dnf.conf"
        self.conf.write_text("[main]\n")
        self.addCleanup(self._tmp.cleanup)

    def repo_file(self, name, text):
        (self.reposdir / name).write_text(text)


class TestScan(TempTree):
    def test_records_file_and_line_for_each_header(self):
        self.repo_file("a.repo", "[one]\nbaseurl=x\n[two]\n")
        found = scan_repo_ids(self.reposdir, self.root)
        self.assertEqual(found["one"][0].line, 1)
        self.assertEqual(found["two"][0].line, 3)
        self.assertEqual(found["one"][0].path, "dnf/repos.d/a.repo")

    def test_commented_headers_do_not_count(self):
        self.repo_file("a.repo", "#[ghost]\n ; [also-ghost]\n[real]\n")
        found = scan_repo_ids(self.reposdir, self.root)
        self.assertEqual(list(found), ["real"])

    def test_main_is_not_a_repo(self):
        self.repo_file("a.repo", "[main]\n[real]\n")
        self.assertEqual(list(scan_repo_ids(self.reposdir, self.root)), ["real"])

    def test_leading_whitespace_is_allowed(self):
        self.repo_file("a.repo", "   [indented]\n")
        self.assertIn("indented", scan_repo_ids(self.reposdir, self.root))

    def test_crlf_files_parse_the_same(self):
        self.repo_file("a.repo", "[crlf]\r\nbaseurl=x\r\n")
        self.assertIn("crlf", scan_repo_ids(self.reposdir, self.root))

    def test_only_dot_repo_files_are_read(self):
        self.repo_file("a.repo", "[yes]\n")
        (self.reposdir / "b.conf").write_text("[no]\n")
        self.assertEqual(list(scan_repo_ids(self.reposdir, self.root)), ["yes"])

    def test_path_outside_root_is_left_absolute(self):
        other = Path(self._tmp.name) / "elsewhere"
        other.mkdir()
        (other / "x.repo").write_text("[outside]\n")
        found = scan_repo_ids(other, Path("/nowhere"))
        self.assertTrue(found["outside"][0].path.startswith("/"))


class TestUniqueness(TempTree):
    def test_passes_when_every_id_is_unique(self):
        self.repo_file("a.repo", "[one]\n")
        self.repo_file("b.repo", "[two]\n")
        self.assertIsNone(check_unique_repoids(self.reposdir, self.root, self.conf))

    def test_raises_on_a_duplicate_across_files(self):
        self.repo_file("a.repo", "[dup]\n")
        self.repo_file("b.repo", "[dup]\n")
        with self.assertRaises(DuplicateRepoIds):
            check_unique_repoids(self.reposdir, self.root, self.conf)

    def test_raises_on_a_duplicate_within_one_file(self):
        self.repo_file("a.repo", "[dup]\nbaseurl=x\n[dup]\n")
        with self.assertRaises(DuplicateRepoIds):
            check_unique_repoids(self.reposdir, self.root, self.conf)

    def test_an_unrelated_duplicate_still_blocks(self):
        # Deliberately global: the ambiguity will bite whoever syncs that repo next.
        self.repo_file("a.repo", "[wanted]\n")
        self.repo_file("b.repo", "[other]\n")
        self.repo_file("c.repo", "[other]\n")
        with self.assertRaises(DuplicateRepoIds):
            check_unique_repoids(self.reposdir, self.root, self.conf)

    def test_report_is_indented_two_and_four_and_in_first_seen_order(self):
        self.repo_file("a.repo", "[zebra]\n[alpha]\n")
        self.repo_file("b.repo", "[zebra]\n[alpha]\n")
        with self.assertRaises(DuplicateRepoIds) as caught:
            check_unique_repoids(self.reposdir, self.root, self.conf)
        lines = caught.exception.render().splitlines()
        self.assertEqual(lines[0], "  zebra")          # a.repo sorts first, zebra is
        self.assertTrue(lines[1].startswith("    "))   # its first header
        self.assertEqual(lines[3], "  alpha")

    def test_each_duplicate_is_reported_once(self):
        self.repo_file("a.repo", "[dup]\n")
        self.repo_file("b.repo", "[dup]\n")
        self.repo_file("c.repo", "[dup]\n")
        with self.assertRaises(DuplicateRepoIds) as caught:
            check_unique_repoids(self.reposdir, self.root, self.conf)
        rendered = caught.exception.render()
        self.assertEqual(rendered.count("  dup\n"), 1)
        self.assertEqual(rendered.count(".repo:"), 3)

    def test_empty_reposdir_warns_rather_than_failing(self):
        message = check_unique_repoids(self.reposdir, self.root, self.conf)
        self.assertIsNotNone(message)
        self.assertIn("no *.repo files", message)
        self.assertIn(str(self.conf), message)


class TestDnfConf(TempTree):
    def test_reads_cachedir(self):
        self.conf.write_text("[main]\ncachedir=/var/cache/x\n")
        self.assertEqual(dnf_cachedir(self.conf), "/var/cache/x")

    def test_tolerates_surrounding_whitespace(self):
        self.conf.write_text("[main]\n  cachedir  =  /var/cache/y  \n")
        self.assertEqual(dnf_cachedir(self.conf), "/var/cache/y")

    def test_last_definition_wins(self):
        self.conf.write_text("cachedir=/first\ncachedir=/second\n")
        self.assertEqual(dnf_cachedir(self.conf), "/second")

    def test_does_not_match_a_similarly_named_key(self):
        self.conf.write_text("cachedir_extra=/no\n")
        self.assertIsNone(dnf_cachedir(self.conf))

    def test_absent_key_or_file_is_none(self):
        self.conf.write_text("[main]\n")
        self.assertIsNone(dnf_cachedir(self.conf))
        self.assertIsNone(dnf_cachedir(self.root / "nope.conf"))


if __name__ == "__main__":
    unittest.main()
