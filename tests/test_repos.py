"""The repos.d scan and dnf.conf reading.

The integration suite checks the refusal end to end.  These pin the parsing rules it
only touches in passing: which lines count as headers, how [main] and comments are
treated, and the first-seen ordering the report depends on.

    pytest
"""

from pathlib import Path

import pytest

from reposync_snapshot.repos import (
    DuplicateRepoIds,
    check_unique_repoids,
    dnf_cachedir,
    known_repo_ids,
    names_are_resolvable,
    scan_repo_ids,
)


@pytest.fixture
def tree(tmp_path):
    """A ROOT with dnf/repos.d/ and a dnf.conf, plus a helper to add .repo files."""
    reposdir = tmp_path / "dnf" / "repos.d"
    reposdir.mkdir(parents=True)
    conf = tmp_path / "dnf" / "dnf.conf"
    conf.write_text("[main]\n")

    class Tree:
        root = tmp_path
        def __init__(self):
            self.reposdir = reposdir
            self.conf = conf
        def repo(self, name, text):
            (reposdir / name).write_text(text)
        def scan(self):
            return scan_repo_ids(reposdir, tmp_path)
        def check(self):
            return check_unique_repoids(reposdir, tmp_path, conf)

    return Tree()


#-- scanning ------------------------------------------------------------------


def test_records_file_and_line_for_each_header(tree):
    tree.repo("a.repo", "[one]\nbaseurl=x\n[two]\n")
    found = tree.scan()
    assert found["one"][0].line == 1
    assert found["two"][0].line == 3
    assert found["one"][0].path == "dnf/repos.d/a.repo"


def test_commented_headers_do_not_count(tree):
    tree.repo("a.repo", "#[ghost]\n ; [also-ghost]\n[real]\n")
    assert list(tree.scan()) == ["real"]


def test_main_is_not_a_repo(tree):
    tree.repo("a.repo", "[main]\n[real]\n")
    assert list(tree.scan()) == ["real"]


def test_leading_whitespace_is_allowed(tree):
    tree.repo("a.repo", "   [indented]\n")
    assert "indented" in tree.scan()


def test_crlf_files_parse_the_same(tree):
    tree.repo("a.repo", "[crlf]\r\nbaseurl=x\r\n")
    assert "crlf" in tree.scan()


def test_only_dot_repo_files_are_read(tree):
    tree.repo("a.repo", "[yes]\n")
    (tree.reposdir / "b.conf").write_text("[no]\n")
    assert list(tree.scan()) == ["yes"]


def test_path_outside_root_is_left_absolute(tmp_path):
    other = tmp_path / "elsewhere"
    other.mkdir()
    (other / "x.repo").write_text("[outside]\n")
    found = scan_repo_ids(other, Path("/nowhere"))
    assert found["outside"][0].path.startswith("/")


#-- uniqueness ----------------------------------------------------------------


def test_passes_when_every_id_is_unique(tree):
    tree.repo("a.repo", "[one]\n")
    tree.repo("b.repo", "[two]\n")
    assert tree.check() is None


def test_raises_on_a_duplicate_across_files(tree):
    tree.repo("a.repo", "[dup]\n")
    tree.repo("b.repo", "[dup]\n")
    with pytest.raises(DuplicateRepoIds):
        tree.check()


def test_raises_on_a_duplicate_within_one_file(tree):
    tree.repo("a.repo", "[dup]\nbaseurl=x\n[dup]\n")
    with pytest.raises(DuplicateRepoIds):
        tree.check()


def test_an_unrelated_duplicate_still_blocks(tree):
    # Deliberately global: the ambiguity will bite whoever syncs that repo next.
    tree.repo("a.repo", "[wanted]\n")
    tree.repo("b.repo", "[other]\n")
    tree.repo("c.repo", "[other]\n")
    with pytest.raises(DuplicateRepoIds):
        tree.check()


def test_report_indentation_and_first_seen_order(tree):
    tree.repo("a.repo", "[zebra]\n[alpha]\n")
    tree.repo("b.repo", "[zebra]\n[alpha]\n")
    with pytest.raises(DuplicateRepoIds) as caught:
        tree.check()
    lines = caught.value.render().splitlines()
    assert lines[0] == "  zebra"            # a.repo sorts first, zebra is its first
    assert lines[1].startswith("    ")      # header, so zebra is seen first
    assert lines[3] == "  alpha"


def test_each_duplicate_is_reported_once(tree):
    for name in ["a.repo", "b.repo", "c.repo"]:
        tree.repo(name, "[dup]\n")
    with pytest.raises(DuplicateRepoIds) as caught:
        tree.check()
    rendered = caught.value.render()
    assert rendered.count("  dup\n") == 1
    assert rendered.count(".repo:") == 3


def test_empty_reposdir_warns_rather_than_failing(tree):
    message = tree.check()
    assert message is not None
    assert "no *.repo files" in message
    assert str(tree.conf) in message


#-- which repo ids exist ------------------------------------------------------


def test_known_ids_come_from_repos_d(tree):
    tree.repo("a.repo", "[one]\n[two]\n")
    assert known_repo_ids(tree.reposdir, tree.root, tree.conf) == {"one", "two"}


def test_known_ids_include_dnf_conf_itself(tree):
    # A repository may legitimately live in the main config rather than repos.d.
    tree.repo("a.repo", "[from-repos-d]\n")
    tree.conf.write_text("[main]\ncachedir=/x\n\n[from-conf]\nbaseurl=y\n")
    assert known_repo_ids(tree.reposdir, tree.root, tree.conf) == {
        "from-repos-d", "from-conf",
    }


def test_known_ids_exclude_main(tree):
    tree.conf.write_text("[main]\ncachedir=/x\n")
    assert known_repo_ids(tree.reposdir, tree.root, tree.conf) == set()


def test_known_ids_ignore_commented_sections(tree):
    tree.repo("a.repo", "#[ghost]\n[real]\n")
    assert known_repo_ids(tree.reposdir, tree.root, tree.conf) == {"real"}


def test_names_are_resolvable_when_literal():
    assert names_are_resolvable({"sdr-basesystem", "other_1"})


@pytest.mark.parametrize("name", ["sdr-$releasever", "repo-$basearch-x"])
def test_names_are_not_resolvable_with_a_variable(name):
    # dnf substitutes from varsdir before the id exists; we do not expand, so
    # membership in the set would prove nothing.
    assert not names_are_resolvable({"fine", name})


#-- dnf.conf ------------------------------------------------------------------


@pytest.mark.parametrize("text,expected", [
    ("[main]\ncachedir=/var/cache/x\n", "/var/cache/x"),
    ("[main]\n  cachedir  =  /var/cache/y  \n", "/var/cache/y"),
    ("cachedir=/first\ncachedir=/second\n", "/second"),      # last wins
    ("cachedir_extra=/no\n", None),                          # not a prefix match
    ("[main]\n", None),
])
def test_dnf_cachedir(tree, text, expected):
    tree.conf.write_text(text)
    assert dnf_cachedir(tree.conf) == expected


def test_dnf_cachedir_missing_file_is_none(tmp_path):
    assert dnf_cachedir(tmp_path / "nope.conf") is None
