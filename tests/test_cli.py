"""Argument parsing.

tests/smoke.sh covers the five validation messages it greps.  These pin the rest of
the surface -- defaults, repeatable flags, the negating options -- which the
integration suite only exercises incidentally.

    pytest
"""

import pytest

from reposync_snapshot import EX_USAGE
from reposync_snapshot.cli import parse_args, usage_text
from reposync_snapshot.settings import DEFAULT_ARCHES

PROG = "reposync-snapshot"


def parse(*argv):
    return parse_args(list(argv), PROG)


@pytest.fixture
def usage_error(capsys):
    """Assert argv is rejected with EX_USAGE, returning what went to stderr."""
    def _check(*argv, message=None):
        with pytest.raises(SystemExit) as caught:
            parse(*argv)
        assert caught.value.code == EX_USAGE
        err = capsys.readouterr().err
        if message is not None:
            assert message in err
        return err
    return _check


#-- defaults ------------------------------------------------------------------


def test_arches_are_left_empty_for_the_config_to_fill():
    # The default now lives in settings, so an unspecified -a means "whatever the
    # configuration says" rather than being decided here.
    assert parse("myrepo").arches == []


def test_defaults_are_the_permissive_ones():
    opts = parse("myrepo")
    assert opts.do_seed
    assert opts.do_seed_verify
    assert opts.do_createrepo
    assert opts.do_latest
    assert not opts.dry_run
    assert opts.keep == 0


def test_unset_paths_stay_none_for_later_defaulting_against_root():
    opts = parse("myrepo")
    assert opts.config is None
    assert opts.snapshot_root is None


#-- flags ---------------------------------------------------------------------


def test_arch_is_repeatable_and_replaces_the_default():
    assert parse("-a", "i686", "-a", "aarch64", "r").arches == ["i686", "aarch64"]


@pytest.mark.parametrize("flag,attr", [
    ("--no-seed", "do_seed"),
    ("--no-seed-verify", "do_seed_verify"),
    ("--no-createrepo", "do_createrepo"),
    ("--no-latest", "do_latest"),
])
def test_negating_flags(flag, attr):
    assert getattr(parse(flag, "r"), attr) is False


@pytest.mark.parametrize("short,long,args", [
    ("-k", "--keep", ["3"]),
    ("-s", "--snapshot", ["2026-01-01.0"]),
    ("-c", "--config", ["/tmp/c"]),
])
def test_short_and_long_forms_agree(short, long, args):
    assert parse(short, *args, "r") == parse(long, *args, "r")


def test_dry_run_short_and_long_agree():
    assert parse("-n", "r") == parse("--dry-run", "r")


def test_keep_is_parsed_as_an_integer():
    assert parse("-k", "12", "r").keep == 12


def test_repo_ids_may_contain_dots_dashes_underscores():
    assert parse("sdr-sle-15-sp6.module_x").repoid == "sdr-sle-15-sp6.module_x"


#-- rejections ----------------------------------------------------------------


def test_no_repoid_prints_usage_without_a_message(usage_error):
    assert "Usage:" in usage_error()


def test_extra_positionals(usage_error):
    usage_error("a", "b", message="exactly one REPOID")


@pytest.mark.parametrize("bad", ["bad/id", "bad id", "bad$id"])
def test_invalid_repo_id(usage_error, bad):
    usage_error(bad, message="invalid repo id")


def test_non_numeric_keep(usage_error):
    usage_error("-k", "abc", "r", message="non-negative integer")


def test_negative_keep_is_not_a_digit_string(usage_error):
    usage_error("-k", "-1", "r")


def test_retry_and_force_conflict(usage_error):
    usage_error("--retry", "--force", "r", message="mutually exclusive")


def test_seed_and_no_seed_conflict(usage_error):
    usage_error("--seed", "2026-01-01.0", "--no-seed", "r",
                message="--seed and --no-seed conflict")


def test_unknown_option_uses_the_shell_wording(usage_error):
    # argparse would say "unrecognized arguments"; the contract says otherwise.
    usage_error("--nope", "r", message="unknown option: --nope")


#-- help ----------------------------------------------------------------------


def test_help_exits_zero_on_stdout(capsys):
    with pytest.raises(SystemExit) as caught:
        parse("--help")
    assert caught.value.code == 0
    assert "Usage:" in capsys.readouterr().out


@pytest.mark.parametrize("flag", [
    "--snapshot", "--retry", "--force", "--config", "--snapshot-root",
    "--arch", "--seed", "--no-seed", "--no-seed-verify", "--keep", "--dry-run",
    "--no-createrepo", "--no-latest", "--quiet", "--help",
])
def test_usage_documents_every_flag_the_parser_accepts(flag):
    assert flag in usage_text(PROG)
