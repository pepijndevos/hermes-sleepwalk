"""Real bwrap tests for sleepwalk.overlay."""

import os
import tempfile
import unittest
from pathlib import Path

from sleepwalk.overlay import OverlaySession, is_opaque_dir, is_whiteout, rmtree_force

SCRATCH_BASE = Path.home() / ".hermes" / "cache" / "scratch"


class TestOverlaySession(unittest.TestCase):
    def setUp(self):
        SCRATCH_BASE.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="sleepwalk-test-overlay-", dir=SCRATCH_BASE))
        self.mirror = self.root / "mirror"
        self.work = self.root / "session"
        self.temp_dir = self.root / "hermes_tmp"
        self.mirror.mkdir()
        self.temp_dir.mkdir()
        # A desktop path that does not exist on this host.
        self.desktop_path = "/home/sleepwalk_virtual_desktop/workspace"

        (self.mirror / "hello.txt").write_text("hello from mirror\n", encoding="utf-8")
        (self.mirror / "sub").mkdir()
        (self.mirror / "sub" / "nested.txt").write_text("nested\n", encoding="utf-8")
        (self.mirror / "dir_replace").mkdir()
        (self.mirror / "dir_replace" / "old.txt").write_text("old\n", encoding="utf-8")

        self.session = OverlaySession(
            self.mirror,
            self.desktop_path,
            work_root=self.work,
            temp_dir=self.temp_dir,
        )

    def tearDown(self):
        self.session.cleanup()
        rmtree_force(self.root)

    def test_reads_mirror_and_writes_stay_in_session_layer(self):
        r1 = self.session.run("cat hello.txt")
        self.assertEqual(r1.returncode, 0)
        self.assertFalse(r1.needs_desktop)
        self.assertEqual(r1.output, "hello from mirror\n")

        r2 = self.session.run("echo edited > hello.txt && echo created > new.txt")
        self.assertEqual(r2.returncode, 0)
        self.assertFalse(r2.needs_desktop)

        # Next command sees persisted edits from session layer.
        r3 = self.session.run("cat hello.txt && cat new.txt")
        self.assertEqual(r3.returncode, 0)
        self.assertEqual(r3.output, "edited\ncreated\n")

        # Mirror is completely untouched.
        self.assertEqual((self.mirror / "hello.txt").read_text(), "hello from mirror\n")
        self.assertFalse((self.mirror / "new.txt").exists())

    def test_hermes_temp_dir_is_writable_and_persists(self):
        snap = self.temp_dir / "snap.sh"
        r = self.session.run(f"echo 'export FOO=1' > {snap} && cat {snap}")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(snap.read_text().strip(), "export FOO=1")

    def test_stdin_piping_works(self):
        r = self.session.run("cat > piped.txt && cat piped.txt", stdin_data="line1\nline2")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.output, "line1\nline2")
        self.assertEqual((self.session.session_upper / "piped.txt").read_text(), "line1\nline2")

    def test_network_is_unshared(self):
        # With --unshare-net, only loopback exists (and even lo is down unless configured),
        # so attempting to read non-lo interfaces or connect out fails.
        r = self.session.run("ls /sys/class/net 2>/dev/null || true")
        self.assertEqual(r.returncode, 0)
        # /sys isn't mounted at all; check /proc/net/route has no default gateway.
        r2 = self.session.run("cat /proc/net/route")
        self.assertEqual(r2.returncode, 0)
        # Header line only (no routes in unshared netns).
        lines = [ln for ln in r2.output.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1, f"expected no routes in unshared netns, got: {r2.output}")

    def test_missing_command_exit_127_discards_writes(self):
        r = self.session.run("echo partial > partial.txt && nonexistent_desktop_cmd_xyz")
        self.assertEqual(r.returncode, 127)
        self.assertTrue(r.needs_desktop)
        self.assertIn("nonexistent_desktop_cmd_xyz", r.missing_commands)

        # Partial write must NOT have been merged into the session layer.
        self.assertFalse((self.session.session_upper / "partial.txt").exists())
        r2 = self.session.run("ls -A")
        self.assertNotIn("partial.txt", r2.output)

    def test_missing_command_masked_by_or_true_still_triggers_needs_desktop(self):
        r = self.session.run("echo masked > masked.txt; nonexistent_desktop_cmd_xyz || true")
        self.assertEqual(r.returncode, 0)
        self.assertTrue(r.needs_desktop)
        self.assertIn("nonexistent_desktop_cmd_xyz", r.missing_commands)
        self.assertFalse((self.session.session_upper / "masked.txt").exists())

    def test_missing_command_in_pipeline_triggers_needs_desktop(self):
        r = self.session.run("echo piped > piped_bad.txt; nonexistent_desktop_cmd_xyz | cat")
        self.assertEqual(r.returncode, 0)
        self.assertTrue(r.needs_desktop)
        self.assertIn("nonexistent_desktop_cmd_xyz", r.missing_commands)
        self.assertFalse((self.session.session_upper / "piped_bad.txt").exists())

    def test_command_v_probe_does_not_trigger_needs_desktop(self):
        r = self.session.run("command -v nonexistent_desktop_cmd_xyz >/dev/null 2>&1 || echo missing")
        self.assertEqual(r.returncode, 0)
        self.assertFalse(r.needs_desktop)
        self.assertEqual(r.output.strip(), "missing")

    def test_whiteout_deletion_persists_across_commands(self):
        r1 = self.session.run("rm hello.txt sub/nested.txt")
        self.assertEqual(r1.returncode, 0)
        self.assertTrue(is_whiteout(self.session.session_upper / "hello.txt"))
        self.assertTrue(is_whiteout(self.session.session_upper / "sub" / "nested.txt"))

        r2 = self.session.run("test ! -e hello.txt && test ! -e sub/nested.txt && echo gone")
        self.assertEqual(r2.returncode, 0)
        self.assertEqual(r2.output.strip(), "gone")
        # Mirror still has originals.
        self.assertTrue((self.mirror / "hello.txt").exists())
        self.assertTrue((self.mirror / "sub" / "nested.txt").exists())

    def test_delete_then_recreate_directory_stays_opaque(self):
        # Command 1 deletes dir_replace (creates whiteout in session_upper).
        r1 = self.session.run("rm -rf dir_replace")
        self.assertEqual(r1.returncode, 0)
        self.assertTrue(is_whiteout(self.session.session_upper / "dir_replace"))

        # Command 2 recreates dir_replace with new.txt (must become opaque so old.txt does not resurrect).
        r2 = self.session.run("mkdir dir_replace && echo fresh > dir_replace/new.txt")
        self.assertEqual(r2.returncode, 0)
        self.assertTrue(is_opaque_dir(self.session.session_upper / "dir_replace"))

        # Command 3 must see ONLY new.txt, NOT old.txt from mirror.
        r3 = self.session.run("ls -A dir_replace")
        self.assertEqual(r3.returncode, 0)
        self.assertEqual(r3.output.strip(), "new.txt")

    def test_replace_dir_with_file_then_back_to_dir(self):
        r1 = self.session.run("rm -rf dir_replace && echo filecontent > dir_replace")
        self.assertEqual(r1.returncode, 0)
        r2 = self.session.run("cat dir_replace")
        self.assertEqual(r2.output.strip(), "filecontent")

        r3 = self.session.run("rm dir_replace && mkdir dir_replace && echo v2 > dir_replace/v2.txt")
        self.assertEqual(r3.returncode, 0)
        r4 = self.session.run("ls -A dir_replace")
        self.assertEqual(r4.output.strip(), "v2.txt")

    def test_create_then_delete_session_only_file_leaves_no_whiteout(self):
        r1 = self.session.run("echo temp > temp_only.txt")
        self.assertEqual(r1.returncode, 0)
        self.assertTrue((self.session.session_upper / "temp_only.txt").exists())

        r2 = self.session.run("rm temp_only.txt")
        self.assertEqual(r2.returncode, 0)
        self.assertFalse(os.path.lexists(self.session.session_upper / "temp_only.txt"))

    def test_host_bin_not_in_allowlist_is_blocked(self):
        # python3 is installed on host but NOT in DEFAULT_ALLOWLIST.
        r = self.session.run("python3 --version")
        self.assertEqual(r.returncode, 127)
        self.assertTrue(r.needs_desktop)
        self.assertIn("python3", r.missing_commands)


if __name__ == "__main__":
    unittest.main()
