"""Seed verification and mutation detection.

The integration suite proves these work through a whole sync.  These pin the
decisions inside them -- particularly that a changed checksum *type* is not treated
as a changed checksum, which if it were would unlink an entire tree the first time
upstream moved from sha256 to sha512.

    pytest
"""

import gzip
import os
from pathlib import Path

import pytest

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


@pytest.fixture
def write_primary(tmp_path):
    def _write(name, packages, gz=False, namespaced=True):
        path = tmp_path / name
        data = primary_xml(packages, namespaced).encode()
        if gz:
            with gzip.open(path, "wb") as fh:
                fh.write(data)
        else:
            path.write_bytes(data)
        return path
    return _write


@pytest.fixture
def diff(write_primary):
    def _diff(seed_pkgs, current_pkgs):
        return primary_diff(
            write_primary("seed.xml", seed_pkgs),
            write_primary("cur.xml", current_pkgs),
        )
    return _diff


#-- parsing -------------------------------------------------------------------


def test_load_primary_reads_gzip_and_plain_identically(write_primary):
    packages = [("Packages/a.rpm", "sha256", "aaa")]
    plain = load_primary(write_primary("p.xml", packages))
    gzipped = load_primary(write_primary("p.xml.gz", packages, gz=True))
    assert plain == gzipped == {"Packages/a.rpm": ("sha256", "aaa")}


def test_load_primary_ignores_the_namespace(write_primary):
    with_ns = load_primary(write_primary("a.xml", [("x.rpm", "sha256", "s")]))
    without = load_primary(
        write_primary("b.xml", [("x.rpm", "sha256", "s")], namespaced=False)
    )
    assert with_ns == without


#-- the comparison ------------------------------------------------------------


def test_changed_checksum_is_reported(diff):
    result = diff([("Packages/a.rpm", "sha256", "old")],
                  [("Packages/a.rpm", "sha256", "new")])
    assert result.changed == ["Packages/a.rpm"]
    assert result.incomparable == 0


def test_identical_checksum_is_not_reported(diff):
    result = diff([("Packages/a.rpm", "sha256", "same")],
                  [("Packages/a.rpm", "sha256", "same")])
    assert result.changed == []


def test_changed_type_counts_as_incomparable_not_changed(diff):
    # The guard that matters: reporting these as changed would unlink the whole tree
    # the first time upstream switched hash algorithms.
    result = diff([("Packages/a.rpm", "sha256", "abc")],
                  [("Packages/a.rpm", "sha512", "abc")])
    assert result.changed == []
    assert result.incomparable == 1


def test_package_gone_upstream_is_left_for_delete(diff):
    assert diff([("Packages/gone.rpm", "sha256", "g")], []).changed == []


def test_package_new_upstream_is_not_our_concern(diff):
    assert diff([], [("Packages/new.rpm", "sha256", "n")]).changed == []


#-- repomd --------------------------------------------------------------------


@pytest.fixture
def revision(tmp_path):
    def _revision(text):
        path = tmp_path / "repomd.xml"
        path.write_text(text)
        return repomd_revision(path)
    return _revision


def test_revision_single_line(revision):
    assert revision("<repomd><revision>17</revision></repomd>\n") == "17"


def test_revision_multi_line(revision):
    assert revision("<repomd>\n  <revision>18</revision>\n</repomd>\n") == "18"


def test_revision_two_on_one_line_takes_the_last(revision):
    # Matches `sed 's:.*<revision>\(.*\)</revision>.*:\1:p'`, whose leading .* is
    # greedy.  Pathological, but pinned so the port stays faithful.
    assert revision("<revision>A</revision><revision>B</revision>\n") == "B"


def test_revision_absent_is_empty(revision):
    assert revision("<repomd></repomd>\n") == ""


def test_revision_missing_file_is_empty(tmp_path):
    assert repomd_revision(tmp_path / "nope.xml") == ""


#-- locators ------------------------------------------------------------------


def test_primary_in_finds_the_hashed_name(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "abc-primary.xml.gz").write_text("")
    assert primary_in(tmp_path / "a") == tmp_path / "a" / "abc-primary.xml.gz"


def test_primary_in_none_when_absent(tmp_path):
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "repomd.xml").write_text("")
    assert primary_in(tmp_path / "b") is None


def test_dnf_repodata_globs_the_hash_suffix(tmp_path):
    target = tmp_path / "myrepo-a1b2c3" / "repodata"
    target.mkdir(parents=True)
    assert dnf_repodata(str(tmp_path), "myrepo") == target


def test_dnf_repodata_falls_back_to_the_exact_name(tmp_path):
    target = tmp_path / "plainrepo" / "repodata"
    target.mkdir(parents=True)
    assert dnf_repodata(str(tmp_path), "plainrepo") == target


def test_dnf_repodata_none_when_unknown(tmp_path):
    assert dnf_repodata(str(tmp_path), "nosuch") is None


def test_dnf_repodata_none_without_a_cachedir():
    assert dnf_repodata(None, "myrepo") is None


#-- mutation detection --------------------------------------------------------


@pytest.fixture
def seeded(tmp_path):
    """A snapshot hardlinked from a seed, with its state already recorded."""
    seed = tmp_path / "seed" / "Packages"
    snap = tmp_path / "snap"
    seed.mkdir(parents=True)
    (snap / ".meta").mkdir(parents=True)
    (snap / "Packages").mkdir()
    for name, data in [("clobber.rpm", "original"), ("safe.rpm", "safe"),
                       ("gone.rpm", "gone"), ("keep.rpm", "keep")]:
        src = seed / name
        src.write_text(data)
        os.link(src, snap / "Packages" / name)     # what cp -al produces
    record_seed_state(snap)
    return seed, snap


def test_detects_a_rewrite_through_the_shared_inode(seeded):
    # Exactly what librepo's O_TRUNC does to a seeded hardlink.
    seed, snap = seeded
    (snap / "Packages" / "clobber.rpm").write_text("rewritten in place")
    mutated = check_seed_mutation(snap)
    assert [Path(p).name for p in mutated] == ["clobber.rpm"]
    # and the seed really was changed -- the hazard, not just the bookkeeping
    assert (seed / "clobber.rpm").read_text() == "rewritten in place"


def test_ignores_a_replacement_that_got_a_fresh_inode(seeded):
    seed, snap = seeded
    path = snap / "Packages" / "safe.rpm"
    path.unlink()
    path.write_text("freshly downloaded")
    assert check_seed_mutation(snap) == []
    assert (seed / "safe.rpm").read_text() == "safe"


def test_ignores_a_file_delete_removed(seeded):
    _, snap = seeded
    (snap / "Packages" / "gone.rpm").unlink()
    assert check_seed_mutation(snap) == []


def test_unshared_files_are_never_recorded(seeded):
    _, snap = seeded
    (snap / "Packages" / "solo.rpm").write_text("nlink 1")
    record_seed_state(snap)
    recorded = (snap / ".meta" / SEED_STATE).read_text()
    assert "solo.rpm" not in recorded
    assert "clobber.rpm" in recorded


def test_state_file_is_consumed_and_clean_runs_leave_no_list(seeded):
    _, snap = seeded
    (snap / ".meta" / MUTATED_LIST).write_text("stale\n")
    assert check_seed_mutation(snap) == []
    assert not (snap / ".meta" / SEED_STATE).exists()
    assert not (snap / ".meta" / MUTATED_LIST).exists()


def test_evidence_file_lists_affected_paths(seeded):
    _, snap = seeded
    (snap / "Packages" / "clobber.rpm").write_text("x")
    check_seed_mutation(snap)
    assert "clobber.rpm" in (snap / ".meta" / MUTATED_LIST).read_text()
