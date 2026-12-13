"""Real tests for sleepwalk.replay (overlay changes + base conflict checks + transport seam)."""

import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path

from sleepwalk.overlay import OverlaySession, rmtree_force
from sleepwalk.replay import replay_session

SCRATCH_BASE = Path.home() / ".hermes" / "cache" / "scratch"


class TestReplay(unittest.TestCase):
    def setUp(self):
        SCRATCH_BASE.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="sleepwalk-test-replay-", dir=SCRATCH_BASE))
        self.mirror = self.root / "mirror"
        self.target = self.root / "target"
        self.work = self.root / "session"
        self.desktop_path = "/home/sleepwalk_replay_virtual/proj"

        self.mirror.mkdir()
        (self.mirror / "a.txt").write_text("base-a\n", encoding="utf-8")
        (self.mirror / "keep.txt").write_text("keep\n", encoding="utf-8")
        (self.mirror / "del_me.txt").write_text("delete me\n", encoding="utf-8")
        (self.mirror / "sub").mkdir()
        (self.mirror / "sub" / "b.txt").write_text("base-b\n", encoding="utf-8")
        (self.mirror / "old_dir").mkdir()
        (self.mirror / "old_dir" / "x.txt").write_text("old-x\n", encoding="utf-8")
        shutil.copytree(self.mirror, self.target)

        self.session = OverlaySession(self.mirror, self.desktop_path, work_root=self.work)

    def tearDown(self):
        self.session.cleanup()
        rmtree_force(self.root)

    def test_clean_replay_edits_creates_deletes_opaque_and_modes(self):
        r = self.session.run(
            "echo modified-a > a.txt && "
            "echo brand-new > new.txt && chmod 755 new.txt && "
            "rm del_me.txt && "
            "rm -rf old_dir && mkdir old_dir && echo fresh-y > old_dir/y.txt && "
            "mkdir -p nested/deep && echo deep > nested/deep/file.txt"
        )
        self.assertEqual(r.returncode, 0)
        self.assertFalse(r.needs_desktop)

        res = replay_session(self.mirror, self.session.session_upper, self.target)
        self.assertTrue(res.ok, res.format_conflicts())
        self.assertEqual((self.target / "a.txt").read_text(), "modified-a\n")
        self.assertEqual((self.target / "new.txt").read_text(), "brand-new\n")
        self.assertEqual(stat.S_IMODE((self.target / "new.txt").stat().st_mode), 0o755)
        self.assertFalse((self.target / "del_me.txt").exists())
        self.assertFalse((self.target / "old_dir" / "x.txt").exists())
        self.assertEqual((self.target / "old_dir" / "y.txt").read_text(), "fresh-y\n")
        self.assertEqual((self.target / "nested" / "deep" / "file.txt").read_text(), "deep\n")
        self.assertEqual((self.target / "keep.txt").read_text(), "keep\n")
        # Mirror stays untouched.
        self.assertEqual((self.mirror / "a.txt").read_text(), "base-a\n")
        self.assertTrue((self.mirror / "del_me.txt").exists())

    def test_conflict_reports_all_and_applies_nothing(self):
        # Session edits a.txt, creates new.txt, deletes del_me.txt, edits sub/b.txt.
        r = self.session.run(
            "echo pi-a > a.txt && echo pi-new > new.txt && rm del_me.txt && echo pi-b > sub/b.txt"
        )
        self.assertEqual(r.returncode, 0)

        # Target diverged on THREE paths: a.txt modified, new.txt already created, del_me.txt modified.
        (self.target / "a.txt").write_text("desktop-a\n", encoding="utf-8")
        (self.target / "new.txt").write_text("desktop-new\n", encoding="utf-8")
        (self.target / "del_me.txt").write_text("desktop-edited-del\n", encoding="utf-8")

        res = replay_session(self.mirror, self.session.session_upper, self.target)
        self.assertFalse(res.ok)
        conflict_paths = {c.path for c in res.conflicts}
        self.assertEqual(conflict_paths, {"a.txt", "del_me.txt", "new.txt"})

        # Nothing at all was applied — even the non-conflicting sub/b.txt stayed at desktop version!
        self.assertEqual((self.target / "sub" / "b.txt").read_text(), "base-b\n")
        self.assertEqual((self.target / "a.txt").read_text(), "desktop-a\n")
        self.assertEqual((self.target / "new.txt").read_text(), "desktop-new\n")
        self.assertEqual((self.target / "del_me.txt").read_text(), "desktop-edited-del\n")

    def test_opaque_dir_replacement_detects_extra_file_on_target(self):
        r = self.session.run("rm -rf old_dir && mkdir old_dir && echo fresh > old_dir/fresh.txt")
        self.assertEqual(r.returncode, 0)

        # Target had an extra file added inside old_dir that mirror didn't know about.
        (self.target / "old_dir" / "unseen.txt").write_text("precious\n", encoding="utf-8")

        res = replay_session(self.mirror, self.session.session_upper, self.target)
        self.assertFalse(res.ok)
        self.assertIn("old_dir/unseen.txt", {c.path for c in res.conflicts})
        # Target untouched.
        self.assertEqual((self.target / "old_dir" / "unseen.txt").read_text(), "precious\n")
        self.assertFalse((self.target / "old_dir" / "fresh.txt").exists())

    def test_delete_dir_whiteout_and_transport_prefix_seam(self):
        r = self.session.run("rm -rf old_dir && echo via-prefix > prefix.txt")
        self.assertEqual(r.returncode, 0)

        # Exercise the transport command-prefix seam using a real command prefix (`env --`),
        # the exact same shape as `("ssh", "desk", "--")`.
        res = replay_session(
            self.mirror,
            self.session.session_upper,
            self.target,
            transport=("env", "--"),
        )
        self.assertTrue(res.ok, res.format_conflicts())
        self.assertFalse((self.target / "old_dir").exists())
        self.assertEqual((self.target / "prefix.txt").read_text(), "via-prefix\n")

    def test_empty_session_is_noop(self):
        r = self.session.run("cat a.txt")
        self.assertEqual(r.returncode, 0)
        res = replay_session(self.mirror, self.session.session_upper, self.target)
        self.assertTrue(res.ok)
        self.assertEqual(res.copied, [])
        self.assertEqual(res.deleted, [])


if __name__ == "__main__":
    unittest.main()
