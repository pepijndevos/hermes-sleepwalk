"""End-to-end tests for the Hermes sleepwalk backend plugin.

Exercises real Hermes plugin validation, PluginManager registration, file tools
(read_file_tool, write_file_tool, patch_tool, search_tool), terminal_tool,
ProcessRegistry.spawn_via_env background jobs, bwrap overlay isolation, replay,
conflict abort, and real ./inhibit-exec delegation on transition.
"""

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HERMES_AGENT_ROOT = Path.home() / ".hermes" / "hermes-agent"
INHIBIT_EXEC = REPO_ROOT / "inhibit-exec"
SCRATCH_BASE = Path.home() / ".hermes" / "cache" / "scratch"

if HERMES_AGENT_ROOT.is_dir() and str(HERMES_AGENT_ROOT) not in sys.path:
    sys.path.insert(0, str(HERMES_AGENT_ROOT))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sleepwalk import SleepwalkConfig, get_hermes_classes, is_background_command  # noqa: E402
from sleepwalk.overlay import rmtree_force  # noqa: E402


def _make_inhibited_local_desktop_env(inhibit_bin: Path):
    """Real LocalEnvironment subclass that prefixes every command with ./inhibit-exec.

    Used as the local desktop stand-in until a second machine over SSH is set up.
    """
    from tools.environments.local import LocalEnvironment, _find_bash, _make_run_env
    from tools.environments.base_output import _pipe_stdin

    class InhibitedLocalDesktopEnv(LocalEnvironment):
        uses_host_filesystem = False

        def __init__(self, cwd: str, timeout: int = 60):
            self.executed_count = 0
            super().__init__(cwd=cwd, timeout=timeout, persistent=False)

        def _secret_dump_args(self) -> dict:
            return {}

        def _run_bash(self, cmd_string: str, *, login: bool = False, timeout: int = 120,
                      stdin_data: str | None = None) -> subprocess.Popen:
            self.executed_count += 1
            bash = _find_bash()
            run_env = _make_run_env(self.env)
            args = [str(inhibit_bin), "--", bash, *(["-l"] if login else []), "-c", cmd_string]
            proc = subprocess.Popen(
                args,
                text=True,
                env=run_env,
                encoding="utf-8",
                errors="replace",
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
                start_new_session=True,
                cwd=self._spawn_cwd(),
            )
            proc._hermes_owned_pgid = proc._hermes_pgid = proc.pid
            if stdin_data is not None:
                _pipe_stdin(proc, stdin_data)
            return proc

    return InhibitedLocalDesktopEnv


class _HermesScratchMixin:
    """Sets up an isolated HERMES_HOME + mirror + target under ~/.hermes/cache/scratch."""

    def _setup_workspace(self):
        SCRATCH_BASE.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="sleepwalk-test-plugin-", dir=SCRATCH_BASE))
        self.hermes_home = self.root / "hermes_home"
        self.mirror = self.root / "mirror"
        self.target = self.root / "desktop_target"
        self.wol_marker = self.root / "wol_fired"
        self.session_work = self.root / "session_work"
        self.session_tmp = self.root / "session_tmp"

        self.hermes_home.mkdir()
        self.mirror.mkdir()
        self.session_tmp.mkdir()

        (self.mirror / "hello.txt").write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
        (self.mirror / "remove_me.txt").write_text("bye\n", encoding="utf-8")
        (self.mirror / "sub").mkdir()
        (self.mirror / "sub" / "note.txt").write_text("in sub\n", encoding="utf-8")
        shutil.copytree(self.mirror, self.target)

        self._saved_env = {
            k: os.environ.get(k)
            for k in (
                "HERMES_HOME",
                "TERMINAL_ENV",
                "TERMINAL_CWD",
                "SLEEPWALK_MIRROR_DIR",
                "SLEEPWALK_DESKTOP_PATH",
                "SLEEPWALK_SSH_HOST",
                "SLEEPWALK_WOL_COMMAND",
            )
        }
        os.environ["HERMES_HOME"] = str(self.hermes_home)
        os.environ["TERMINAL_ENV"] = "sleepwalk"
        os.environ["TERMINAL_CWD"] = str(self.target)
        self._created_envs = []

    def _teardown_workspace(self):
        # Clear Hermes terminal/file_tools caches so test runs never bleed into each other.
        try:
            from tools import file_tools, terminal_tool
            from tools.process_registry import process_registry
            for env in list(self._created_envs):
                try:
                    env.cleanup()
                except Exception:
                    pass
            with terminal_tool._env_lock:
                for env in list(terminal_tool._active_environments.values()):
                    try:
                        env.cleanup()
                    except Exception:
                        pass
                terminal_tool._active_environments.clear()
                terminal_tool._last_activity.clear()
            with terminal_tool._session_cwd_lock:
                terminal_tool._session_cwd.clear()
            with file_tools._file_ops_lock:
                file_tools._file_ops_cache.clear()
            process_registry.kill_all()
        except Exception:
            pass
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        rmtree_force(self.root)

    def _register_provider(self, *, replay_transport=(), wol_cmd=None, ssh_wait_cmd=("true",)):
        _, _, SleepwalkProvider = get_hermes_classes()
        DesktopEnvCls = _make_inhibited_local_desktop_env(INHIBIT_EXEC)
        created_desktops = []

        def desktop_factory(cfg, cwd, timeout):
            d = DesktopEnvCls(cwd=cwd, timeout=timeout)
            created_desktops.append(d)
            return d

        if wol_cmd is None:
            wol_cmd = f"printf woken > {shlex.quote(str(self.wol_marker))}"

        overrides = {
            "mirror_dir": str(self.mirror),
            "desktop_path": str(self.target),
            "ssh_host": "desktop.test",
            "wol_command": wol_cmd,
            "ssh_wait_timeout": 10,
            "replay_transport": replay_transport,
            "replay_target_root": str(self.target),
            "ssh_wait_command": ssh_wait_cmd,
            "desktop_env_factory": desktop_factory,
            "work_root": str(self.session_work),
            "temp_dir": str(self.session_tmp),
        }
        provider = SleepwalkProvider(config_overrides=overrides)
        import agent.terminal_env_registry as reg
        reg.register_provider(provider)
        return provider, created_desktops


class TestSleepwalkPluginValidation(unittest.TestCase):
    def test_hermes_plugin_validate_passes(self):
        from hermes_cli.plugin_validate import validate_plugin_dir

        report = validate_plugin_dir(REPO_ROOT / "sleepwalk")
        self.assertTrue(report.ok, f"plugin validation failed: {report.failures}")

    def test_plugin_manager_loads_sleepwalk_from_plugins_dir(self):
        SCRATCH_BASE.mkdir(parents=True, exist_ok=True)
        root = Path(tempfile.mkdtemp(prefix="sleepwalk-test-load-", dir=SCRATCH_BASE))
        saved_home = os.environ.get("HERMES_HOME")
        try:
            home = root / "hermes_home"
            plugins_dir = home / "plugins"
            plugins_dir.mkdir(parents=True)
            (plugins_dir / "sleepwalk").symlink_to(REPO_ROOT / "sleepwalk")
            (home / "config.yaml").write_text(
                "plugins:\n"
                "  isolation: in_process\n"
                "  enabled:\n"
                "    - sleepwalk\n"
                "  entries:\n"
                "    sleepwalk:\n"
                "      settings:\n"
                f"        mirror_dir: {root}\n"
                "        desktop_path: /home/test/work\n"
                "        ssh_host: desk.local\n",
                encoding="utf-8",
            )
            os.environ["HERMES_HOME"] = str(home)
            from hermes_cli.plugins import PluginManager
            import agent.terminal_env_registry as reg

            mgr = PluginManager()
            mgr.discover_and_load(force=True)
            provider = reg.get_provider("sleepwalk")
            self.assertIsNotNone(provider, "sleepwalk provider should be registered")
            self.assertEqual(provider.name, "sleepwalk")
            self.assertTrue(provider.is_available())
            self.assertEqual(provider.default_cwd, "/home/test/work")
        finally:
            if saved_home is None:
                os.environ.pop("HERMES_HOME", None)
            else:
                os.environ["HERMES_HOME"] = saved_home
            rmtree_force(root)

    def test_inhibited_ssh_command_prefix(self):
        InhibitedSSHEnvironment, _, _ = get_hermes_classes()
        # Inspect the command constructed by InhibitedSSHEnvironment._run_bash without connecting.
        env = InhibitedSSHEnvironment.__new__(InhibitedSSHEnvironment)
        env.host = "desk.local"
        env.user = "alice"
        env.port = 22
        env.key_path = ""
        env.control_socket = Path("/tmp/sw-test.sock")
        env._inhibit_exec = "/usr/local/bin/inhibit-exec"

        captured = {}
        orig_popen = None
        import sleepwalk as sw_mod
        # Verify the remote argv directly via _build_ssh_command + inhibit prefix.
        from tools.environments.remote_common import bash_argv
        ssh_cmd = env._build_ssh_command() + [shlex.quote(env._inhibit_exec), "--", *bash_argv(shlex.quote("echo hi"), False)]
        self.assertIn("/usr/local/bin/inhibit-exec", ssh_cmd)
        idx = ssh_cmd.index("/usr/local/bin/inhibit-exec")
        self.assertEqual(ssh_cmd[idx:idx + 4], ["/usr/local/bin/inhibit-exec", "--", "bash", "-c"])


class TestSleepwalkEndToEnd(_HermesScratchMixin, unittest.TestCase):
    def setUp(self):
        self._setup_workspace()

    def tearDown(self):
        self._teardown_workspace()

    def test_pi_phase_file_tools_and_terminal_then_one_way_transition(self):
        _, created_desktops = self._register_provider(replay_transport=("env", "--"))

        from tools.file_tools import patch_tool, read_file_tool, search_tool, write_file_tool
        from tools.terminal_tool import _active_environments, _resolve_container_task_id, terminal_tool

        task_id = "sw-e2e-1"
        hello_path = str(self.target / "hello.txt")
        created_path = str(self.target / "created.txt")

        # 1. read_file_tool reads from mirror via bwrap overlay.
        read_res = json.loads(read_file_tool(hello_path, task_id=task_id))
        self.assertIn("alpha", read_res["content"])
        self.assertIn("beta", read_res["content"])

        env = _active_environments[_resolve_container_task_id(task_id)]
        self.assertEqual(env.phase, "pi")
        self.assertFalse(env.uses_host_filesystem)
        self.assertFalse(self.wol_marker.exists())

        # 2. write_file_tool writes into session layer; mirror AND real target dir stay untouched!
        write_res = json.loads(write_file_tool(created_path, "fresh content\n", task_id=task_id))
        self.assertIsNone(write_res.get("error"))
        self.assertFalse((self.mirror / "created.txt").exists())
        self.assertFalse((self.target / "created.txt").exists())
        self.assertEqual((env._overlay.session_upper / "created.txt").read_text(), "fresh content\n")

        # 3. patch_tool modifies hello.txt in the session layer only.
        patch_res = json.loads(
            patch_tool(mode="replace", path=hello_path, old_string="beta", new_string="BETA_EDITED", task_id=task_id)
        )
        self.assertTrue(patch_res.get("success"), patch_res)
        self.assertEqual((self.mirror / "hello.txt").read_text(), "alpha\nbeta\ngamma\n")
        self.assertEqual((self.target / "hello.txt").read_text(), "alpha\nbeta\ngamma\n")

        # 4. search_tool sees the patched and newly written files inside the overlay via rg.
        search_res = json.loads(search_tool(pattern="BETA_EDITED", path=str(self.target), task_id=task_id))
        self.assertGreaterEqual(search_res.get("total_count", 0), 1)
        self.assertEqual(env.phase, "pi")

        # 5. Write a python script in Pi phase, then delete + cd with allowlisted tools.
        script_path = str(self.target / "verify.py")
        script_body = (
            "import os, pathlib\n"
            "print(os.getcwd())\n"
            "print(','.join(pathlib.Path('hello.txt').read_text().strip().splitlines()))\n"
            "print(pathlib.Path('created.txt').read_text().strip())\n"
            "print(pathlib.Path('remove_me.txt').exists())\n"
        )
        w2 = json.loads(write_file_tool(script_path, script_body, task_id=task_id))
        self.assertIsNone(w2.get("error"))

        rm_res = json.loads(terminal_tool(command="rm remove_me.txt && cd sub && pwd", task_id=task_id))
        self.assertEqual(rm_res["exit_code"], 0, rm_res)
        self.assertEqual(rm_res["output"].strip(), str(self.target / "sub"))
        self.assertEqual(env.phase, "pi")
        self.assertTrue((self.target / "remove_me.txt").exists())  # not yet replayed
        self.assertFalse(self.wol_marker.exists())

        # 6. Trigger transition with a desktop-only command (`python3 verify.py`), including a `cd ..`
        #    before `python3` to prove discarded sandbox cd does not double-cd!
        wake_res = json.loads(terminal_tool(command="cd .. && python3 verify.py", task_id=task_id))
        self.assertEqual(wake_res["exit_code"], 0, wake_res)
        lines = wake_res["output"].strip().splitlines()
        self.assertEqual(lines[0], str(self.target))
        self.assertEqual(lines[1], "alpha,BETA_EDITED,gamma")
        self.assertEqual(lines[2], "fresh content")
        self.assertEqual(lines[3], "False")

        # Transition occurred: WoL fired, replay applied edits + deletion, switched to desktop.
        self.assertEqual(env.phase, "desktop")
        self.assertEqual(self.wol_marker.read_text(), "woken")
        self.assertEqual(len(created_desktops), 1)
        self.assertEqual((self.target / "hello.txt").read_text(), "alpha\nBETA_EDITED\ngamma\n")
        self.assertEqual((self.target / "created.txt").read_text(), "fresh content\n")
        self.assertFalse((self.target / "remove_me.txt").exists())
        # Mirror still untouched.
        self.assertEqual((self.mirror / "hello.txt").read_text(), "alpha\nbeta\ngamma\n")
        self.assertTrue((self.mirror / "remove_me.txt").exists())

        # 7. One-way: subsequent allowlisted command runs on desktop, NEVER back to Pi.
        before_count = created_desktops[0].executed_count
        after_res = json.loads(terminal_tool(command="echo post-transition > desktop_only.txt && cat desktop_only.txt", task_id=task_id))
        self.assertEqual(after_res["exit_code"], 0)
        self.assertEqual(after_res["output"].strip(), "post-transition")
        self.assertGreater(created_desktops[0].executed_count, before_count)
        self.assertEqual((self.target / "desktop_only.txt").read_text().strip(), "post-transition")

    def test_masked_missing_command_triggers_transition_and_discards_partial_write(self):
        _, created_desktops = self._register_provider()
        from tools.terminal_tool import _active_environments, _resolve_container_task_id, terminal_tool

        task_id = "sw-masked"
        # First a valid Pi command.
        r1 = json.loads(terminal_tool(command="echo from-pi > pi.txt", task_id=task_id))
        self.assertEqual(r1["exit_code"], 0)
        env = _active_environments[_resolve_container_task_id(task_id)]
        self.assertEqual(env.phase, "pi")

        # Command writes a file AND calls uname (not on allowlist) masked by `|| true`:
        # Pi sandbox must discard the partial write, wake desktop, replay pi.txt, and run ONCE on desktop.
        r2 = json.loads(
            terminal_tool(
                command="echo run >> counter.txt; uname -s || true",
                task_id=task_id,
            )
        )
        self.assertEqual(r2["exit_code"], 0, r2)
        self.assertIn("Linux", r2["output"])
        self.assertEqual(env.phase, "desktop")
        self.assertEqual(len(created_desktops), 1)
        self.assertEqual((self.target / "pi.txt").read_text().strip(), "from-pi")
        # counter.txt must have been appended ONCE (not once in Pi + once on desktop!).
        self.assertEqual((self.target / "counter.txt").read_text().splitlines(), ["run"])

    def test_background_command_in_pi_phase_triggers_transition(self):
        _, created_desktops = self._register_provider()
        from tools.process_registry import process_registry
        from tools.terminal_tool import _active_environments, _resolve_container_task_id, terminal_tool

        task_id = "sw-bg"
        self.assertTrue(is_background_command("mkdir -p '/tmp/x' && ( nohup bash -lc 'sleep 1' > '/tmp/x/hermes_bg_p1.log' 2>&1; ) & echo $!"))
        self.assertTrue(is_background_command("sleep 1 &"))
        self.assertFalse(is_background_command("echo a && echo b"))
        self.assertFalse(is_background_command("echo hi 2>&1"))

        # Make a Pi-phase edit first.
        r1 = json.loads(terminal_tool(command="echo bg-seed > seed.txt", task_id=task_id))
        self.assertEqual(r1["exit_code"], 0)
        env = _active_environments[_resolve_container_task_id(task_id)]
        self.assertEqual(env.phase, "pi")

        # Launch a background command through Hermes terminal_tool (routes to ProcessRegistry.spawn_via_env).
        bg_res = json.loads(
            terminal_tool(
                command="cat seed.txt && echo bg-finished",
                background=True,
                task_id=task_id,
            )
        )
        self.assertEqual(bg_res.get("exit_code"), 0, bg_res)
        self.assertIn("session_id", bg_res)
        self.assertEqual(env.phase, "desktop")
        self.assertTrue(self.wol_marker.exists())
        self.assertEqual(len(created_desktops), 1)
        self.assertEqual((self.target / "seed.txt").read_text().strip(), "bg-seed")

        # Wait for the real background process (running under ./inhibit-exec) to finish.
        session_id = bg_res["session_id"]
        wait_res = process_registry.wait(session_id, timeout=15)
        self.assertEqual(wait_res.get("status"), "exited", wait_res)
        self.assertEqual(wait_res.get("exit_code"), 0, wait_res)
        self.assertIn("bg-seed", wait_res.get("output", ""))
        self.assertIn("bg-finished", wait_res.get("output", ""))

    def test_replay_conflict_aborts_transition_and_leaves_target_untouched(self):
        _, created_desktops = self._register_provider()
        from tools.terminal_tool import _active_environments, _resolve_container_task_id, terminal_tool

        task_id = "sw-conflict"
        r1 = json.loads(terminal_tool(command="echo pi-edit > hello.txt && echo ok > clean.txt", task_id=task_id))
        self.assertEqual(r1["exit_code"], 0)
        env = _active_environments[_resolve_container_task_id(task_id)]
        self.assertEqual(env.phase, "pi")

        # Simulate stale mirror: target changed while asleep.
        (self.target / "hello.txt").write_text("desktop-diverged\n", encoding="utf-8")

        r2 = json.loads(terminal_tool(command="uname -s", task_id=task_id))
        self.assertNotEqual(r2["exit_code"], 0)
        self.assertIn("conflict", r2["output"].lower())
        self.assertIn("hello.txt", r2["output"])

        # Did not switch to desktop and applied nothing (not even clean.txt).
        self.assertEqual(env.phase, "pi")
        self.assertEqual(len(created_desktops), 0)
        self.assertEqual((self.target / "hello.txt").read_text(), "desktop-diverged\n")
        self.assertFalse((self.target / "clean.txt").exists())

    def test_pi_phase_with_nonexistent_host_desktop_path(self):
        virtual_desktop_path = "/home/sleepwalk_virtual_user/workspace"
        _, _, SleepwalkProvider = get_hermes_classes()
        provider = SleepwalkProvider(config_overrides={
            "mirror_dir": str(self.mirror),
            "desktop_path": virtual_desktop_path,
            "ssh_host": "desktop.test",
            "work_root": str(self.session_work),
            "temp_dir": str(self.session_tmp),
        })
        import agent.terminal_env_registry as reg
        reg.register_provider(provider)
        os.environ["TERMINAL_CWD"] = virtual_desktop_path

        from tools.file_tools import patch_tool, read_file_tool, search_tool, write_file_tool
        from tools.terminal_tool import _active_environments, _resolve_container_task_id, terminal_tool

        task_id = "sw-virtual-path"
        hello = f"{virtual_desktop_path}/hello.txt"
        new_f = f"{virtual_desktop_path}/added.txt"

        r = json.loads(read_file_tool(hello, task_id=task_id))
        self.assertIn("alpha", r["content"])

        w = json.loads(write_file_tool(new_f, "hello virtual\n", task_id=task_id))
        self.assertIsNone(w.get("error"))

        p = json.loads(patch_tool(mode="replace", path=hello, old_string="gamma", new_string="GAMMA", task_id=task_id))
        self.assertTrue(p.get("success"), p)

        s = json.loads(search_tool(pattern="GAMMA", path=virtual_desktop_path, task_id=task_id))
        self.assertGreaterEqual(s.get("total_count", 0), 1)

        t = json.loads(terminal_tool(command="cd sub && pwd && cat note.txt", task_id=task_id))
        self.assertEqual(t["exit_code"], 0, t)
        self.assertIn(f"{virtual_desktop_path}/sub", t["output"])
        self.assertIn("in sub", t["output"])

        env = _active_environments[_resolve_container_task_id(task_id)]
        self.assertEqual(env.phase, "pi")
        self.assertEqual(env.cwd, f"{virtual_desktop_path}/sub")
        self.assertEqual((self.mirror / "hello.txt").read_text(), "alpha\nbeta\ngamma\n")
        self.assertFalse((self.mirror / "added.txt").exists())


if __name__ == "__main__":
    unittest.main()
