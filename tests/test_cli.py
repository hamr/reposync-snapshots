"""Unit tests for argument parsing.

tests/smoke.sh covers the five validation messages it greps.  These pin the rest of
the surface -- defaults, repeatable flags, the negating options -- which the
integration suite only exercises incidentally.

    python3 -m unittest discover -s tests -t .
"""

import contextlib
import io
import unittest

from reposync_snapshot import EX_USAGE
from reposync_snapshot.cli import DEFAULT_ARCHES, parse_args, usage_text

PROG = "reposync-snapshot"


def parse(*argv):
    return parse_args(list(argv), PROG)


@contextlib.contextmanager
def captured():
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        yield out, err


class TestDefaults(unittest.TestCase):
    def test_bare_repoid_gets_the_default_arches(self):
        self.assertEqual(parse("myrepo").arches, DEFAULT_ARCHES)

    def test_defaults_are_the_permissive_ones(self):
        opts = parse("myrepo")
        self.assertTrue(opts.do_seed)
        self.assertTrue(opts.do_seed_verify)
        self.assertTrue(opts.do_createrepo)
        self.assertTrue(opts.do_latest)
        self.assertFalse(opts.dry_run)
        self.assertEqual(opts.keep, 0)

    def test_unset_paths_stay_none_for_later_defaulting_against_root(self):
        opts = parse("myrepo")
        self.assertIsNone(opts.root)
        self.assertIsNone(opts.conf)
        self.assertIsNone(opts.snapshot_root)


class TestFlags(unittest.TestCase):
    def test_arch_is_repeatable_and_replaces_the_default(self):
        self.assertEqual(parse("-a", "i686", "-a", "aarch64", "r").arches,
                         ["i686", "aarch64"])

    def test_negating_flags(self):
        self.assertFalse(parse("--no-seed", "r").do_seed)
        self.assertFalse(parse("--no-seed-verify", "r").do_seed_verify)
        self.assertFalse(parse("--no-createrepo", "r").do_createrepo)
        self.assertFalse(parse("--no-latest", "r").do_latest)

    def test_short_and_long_forms_agree(self):
        self.assertEqual(parse("-k", "3", "r").keep, parse("--keep", "3", "r").keep)
        self.assertEqual(parse("-n", "r").dry_run, parse("--dry-run", "r").dry_run)
        self.assertEqual(parse("-s", "2026-01-01.0", "r").snapshot_id,
                         parse("--snapshot", "2026-01-01.0", "r").snapshot_id)

    def test_keep_is_an_integer(self):
        self.assertEqual(parse("-k", "12", "r").keep, 12)

    def test_repo_ids_may_contain_dots_dashes_underscores(self):
        self.assertEqual(parse("sdr-sle-15-sp6.module_x").repoid,
                         "sdr-sle-15-sp6.module_x")


class TestRejections(unittest.TestCase):
    def assertUsageError(self, *argv, message=None):
        with captured() as (_, err):
            with self.assertRaises(SystemExit) as caught:
                parse(*argv)
        self.assertEqual(caught.exception.code, EX_USAGE)
        if message:
            self.assertIn(message, err.getvalue())
        return err.getvalue()

    def test_no_repoid_prints_usage_without_a_message(self):
        text = self.assertUsageError()
        self.assertIn("Usage:", text)

    def test_extra_positionals(self):
        self.assertUsageError("a", "b", message="exactly one REPOID")

    def test_invalid_repo_id(self):
        self.assertUsageError("bad/id", message="invalid repo id")
        self.assertUsageError("bad id", message="invalid repo id")

    def test_non_numeric_keep(self):
        self.assertUsageError("-k", "abc", "r", message="non-negative integer")

    def test_negative_keep_is_not_a_digit_string(self):
        self.assertUsageError("-k", "-1", "r")

    def test_retry_and_force_conflict(self):
        self.assertUsageError("--retry", "--force", "r", message="mutually exclusive")

    def test_seed_and_no_seed_conflict(self):
        self.assertUsageError("--seed", "2026-01-01.0", "--no-seed", "r",
                              message="--seed and --no-seed conflict")

    def test_unknown_option_uses_the_shell_wording(self):
        # argparse would say "unrecognized arguments"; the contract says otherwise.
        self.assertUsageError("--nope", "r", message="unknown option: --nope")


class TestHelp(unittest.TestCase):
    def test_help_exits_zero_on_stdout(self):
        with captured() as (out, _):
            with self.assertRaises(SystemExit) as caught:
                parse("--help")
        self.assertEqual(caught.exception.code, 0)
        self.assertIn("Usage:", out.getvalue())

    def test_usage_documents_every_flag_the_parser_accepts(self):
        text = usage_text(PROG)
        for flag in ["--snapshot", "--retry", "--force", "--root", "--snapshot-root",
                     "--conf", "--arch", "--seed", "--no-seed", "--no-seed-verify",
                     "--keep", "--dry-run", "--no-createrepo", "--no-latest",
                     "--quiet", "--help"]:
            with self.subTest(flag=flag):
                self.assertIn(flag, text)


if __name__ == "__main__":
    unittest.main()
