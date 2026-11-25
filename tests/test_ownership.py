"""Unit tests for the ownership checks.

Run unprivileged: GROUP is forced to one the invoking user is already in, the same
trick tests/smoke.sh uses, so there is nothing to set up on the host.

    python3 -m unittest discover -s tests -t .
"""

import grp
import os
import stat
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import reposync_snapshot
from reposync_snapshot import ownership


def _second_group(primary: str):
    for gid in os.getgroups():
        try:
            name = grp.getgrgid(gid).gr_name
        except KeyError:
            continue
        if name != primary:
            return name
    return None


class OwnershipCase(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.group = grp.getgrgid(os.getgid()).gr_name
        self._saved = reposync_snapshot.GROUP
        reposync_snapshot.GROUP = self.group
        ownership.GROUP = self.group
        self.addCleanup(self._restore)

    def _restore(self):
        reposync_snapshot.GROUP = self._saved
        ownership.GROUP = self._saved


class TestEnsureOwned(OwnershipCase):
    def test_creates_setgid_and_group_writable(self):
        target = self.root / "made"
        ownership.ensure_owned(target)
        mode = os.stat(target).st_mode
        self.assertTrue(mode & stat.S_ISGID, "setgid is what makes children inherit")
        self.assertTrue(mode & stat.S_IWGRP)
        self.assertEqual(grp.getgrgid(os.stat(target).st_gid).gr_name, self.group)

    def test_leaves_an_existing_directory_completely_alone(self):
        target = self.root / "pre"
        target.mkdir(mode=0o700)
        os.chmod(target, 0o700)
        ownership.ensure_owned(target)
        self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o700)

    def test_creates_intermediate_parents(self):
        ownership.ensure_owned(self.root / "a" / "b" / "c")
        self.assertTrue((self.root / "a" / "b" / "c").is_dir())


class TestWalkXdev(OwnershipCase):
    def setUp(self):
        super().setUp()
        (self.root / "sub").mkdir()
        (self.root / "sub" / "file").write_text("x")
        (self.root / "top").write_text("x")

    def test_yields_the_root_first(self):
        first = next(iter(ownership.walk_xdev(self.root)))[0]
        self.assertEqual(first, self.root)

    def test_maxdepth_zero_yields_only_the_root(self):
        found = list(ownership.walk_xdev(self.root, maxdepth=0))
        self.assertEqual([p for p, _ in found], [self.root])

    def test_recursive_reaches_nested_files(self):
        names = {p.name for p, _ in ownership.walk_xdev(self.root)}
        self.assertIn("file", names)

    def test_does_not_follow_symlinked_directories(self):
        # find's default -P lists the link but does not descend through it.
        (self.root / "target").mkdir()
        (self.root / "target" / "hidden").write_text("x")
        os.symlink(self.root / "target", self.root / "link")
        found = [str(p) for p, _ in ownership.walk_xdev(self.root)]
        self.assertIn(str(self.root / "link"), found)
        self.assertNotIn(str(self.root / "link" / "hidden"), found)

    def test_missing_directory_yields_nothing(self):
        self.assertEqual(list(ownership.walk_xdev(self.root / "nope")), [])


class TestCheckOwnership(OwnershipCase):
    def setUp(self):
        super().setUp()
        self.tree = self.root / "tree"
        self.tree.mkdir()
        (self.tree / "pkg.rpm").write_text("x")
        for path in [self.tree, self.tree / "pkg.rpm"]:
            os.chmod(path, os.stat(path).st_mode | stat.S_IWGRP)

    def test_passes_on_a_correct_tree(self):
        ownership.check_ownership(self.tree, "tree")      # must not raise

    def test_rejects_a_file_that_is_not_group_writable(self):
        target = self.tree / "pkg.rpm"
        os.chmod(target, 0o644)
        with self.assertRaises(ownership.OwnershipError) as caught:
            ownership.check_ownership(self.tree, "seed snapshot X")
        self.assertIn("not group-writable", caught.exception.lines[0])
        self.assertIn("seed snapshot X", caught.exception.lines[0])
        self.assertEqual(caught.exception.help_target, self.tree)

    def test_depth_zero_ignores_a_bad_child(self):
        os.chmod(self.tree / "pkg.rpm", 0o644)
        ownership.check_ownership(self.tree, "repo dir", 0)   # must not raise

    @unittest.skipIf(_second_group(grp.getgrgid(os.getgid()).gr_name) is None,
                     "needs a second group the test user belongs to")
    def test_rejects_a_wrong_group(self):
        other = _second_group(self.group)
        os.chown(self.tree / "pkg.rpm", -1, grp.getgrnam(other).gr_gid)
        with self.assertRaises(ownership.OwnershipError) as caught:
            ownership.check_ownership(self.tree, "seed snapshot X")
        self.assertIn(f"not in group '{self.group}'", caught.exception.lines[0])


class TestHardlinkProbe(OwnershipCase):
    def test_succeeds_and_leaves_nothing_behind(self):
        seed = self.root / "seed"
        seed.mkdir()
        (seed / "pkg.rpm").write_text("x")
        ownership.check_hardlinkable(seed, self.root)
        self.assertEqual([p for p in os.listdir(self.root) if "linkprobe" in p], [])

    def test_an_empty_seed_proves_nothing_and_passes(self):
        empty = self.root / "empty"
        empty.mkdir()
        ownership.check_hardlinkable(empty, self.root)


class TestOwnershipHelp(OwnershipCase):
    def test_names_the_group_and_target_in_every_command(self):
        text = ownership.ownership_help(Path("/srv/mirror"))
        self.assertIn(f"chgrp {self.group}", text)
        self.assertEqual(text.count("-xdev"), 4)        # 3 commands + the explanation
        self.assertIn("share inodes between snapshots", text)


if __name__ == "__main__":
    unittest.main()
