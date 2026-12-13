"""Hermes terminal backend plugin: Pi-first overlay sandbox with one-way wake & SSH handoff."""

from __future__ import annotations

import contextlib
import getpass
import logging
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

from .overlay import DEFAULT_ALLOWLIST, OverlayCommand, OverlaySession, rmtree_force
from .replay import ReplayResult, replay_session

logger = logging.getLogger(__name__)

# Matches Hermes ProcessRegistry.spawn_via_env's wrapper (`mkdir -p ... && ( nohup bash -lc ... > .../hermes_bg_... ) & ...`)
_SPAWN_VIA_ENV_RE = re.compile(r"\bnohup\b.*hermes_bg_")
# Matches a shell command ending with a single unescaped background `&` (not `&&` or fd redirect `>&` / `<&`).
_TRAILING_BG_RE = re.compile(r"(?<![&<>\\])&\s*$")


def is_background_command(command: str) -> bool:
    """True when *command* is a Hermes background launch or trailing-`&` background job."""
    stripped = command.strip()
    if not stripped:
        return False
    if _SPAWN_VIA_ENV_RE.search(stripped):
        return True
    return bool(_TRAILING_BG_RE.search(stripped))


def _parse_allowlist(raw: Any) -> tuple[str, ...]:
    if not raw:
        return DEFAULT_ALLOWLIST
    if isinstance(raw, str):
        parts = [tok.strip() for tok in re.split(r"[\s,]+", raw) if tok.strip()]
        return tuple(parts) if parts else DEFAULT_ALLOWLIST
    if isinstance(raw, (list, tuple)):
        parts = [str(x).strip() for x in raw if str(x).strip()]
        return tuple(parts) if parts else DEFAULT_ALLOWLIST
    return DEFAULT_ALLOWLIST


def _split_ssh_host(host: str, user: str) -> tuple[str, str]:
    host = host.strip()
    user = user.strip()
    if "@" in host and not user:
        parsed_user, parsed_host = host.split("@", 1)
        return parsed_host.strip(), parsed_user.strip()
    return host, user or getpass.getuser()


@dataclass
class SleepwalkConfig:
    mirror_dir: str
    desktop_path: str
    ssh_host: str
    ssh_user: str = ""
    ssh_port: int = 22
    ssh_key: str = ""
    wol_command: str = ""
    ssh_wait_timeout: int = 90
    inhibit_exec: str = "inhibit-exec"
    allowlist: tuple[str, ...] = DEFAULT_ALLOWLIST
    # Optional seams for local testing / custom deployments:
    replay_transport: tuple[str, ...] | None = None
    replay_target_root: str | None = None
    ssh_wait_command: tuple[str, ...] | str | None = None
    desktop_env_factory: Callable[["SleepwalkConfig", str, int], Any] | None = None
    work_root: str | None = None
    temp_dir: str | None = None

    @property
    def resolved_ssh_target(self) -> tuple[str, str]:
        return _split_ssh_host(self.ssh_host, self.ssh_user)

    def ssh_base_args(self, *, connect_timeout: int = 10) -> list[str]:
        host, user = self.resolved_ssh_target
        args = [
            "ssh",
            "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"ConnectTimeout={connect_timeout}",
        ]
        if self.ssh_port and int(self.ssh_port) != 22:
            args.extend(["-p", str(self.ssh_port)])
        if self.ssh_key:
            args.extend(["-i", os.path.expanduser(self.ssh_key)])
        args.append(f"{user}@{host}")
        return args

    def effective_replay_transport(self) -> tuple[str, ...]:
        if self.replay_transport is not None:
            return tuple(self.replay_transport)
        return (*self.ssh_base_args(connect_timeout=10), "--")

    def effective_replay_target(self) -> str:
        return self.replay_target_root or self.desktop_path

    @classmethod
    def from_sources(cls, ctx: Any = None, overrides: dict[str, Any] | None = None) -> "SleepwalkConfig":
        overrides = overrides or {}

        def _get(key: str, env_name: str, default: Any = "") -> Any:
            if key in overrides and overrides[key] is not None:
                return overrides[key]
            env_val = os.getenv(env_name)
            if env_val is not None and env_val != "":
                return env_val
            if ctx is not None:
                with contextlib.suppress(Exception):
                    val = ctx.get_config(key, None)
                    if val is not None and val != "":
                        return val
            return default

        port_raw = _get("ssh_port", "SLEEPWALK_SSH_PORT", 22)
        wait_raw = _get("ssh_wait_timeout", "SLEEPWALK_SSH_WAIT_TIMEOUT", 90)
        mirror = str(_get("mirror_dir", "SLEEPWALK_MIRROR_DIR", "")).strip()
        desktop = str(_get("desktop_path", "SLEEPWALK_DESKTOP_PATH", "")).strip()
        return cls(
            mirror_dir=os.path.expanduser(mirror) if mirror else "",
            desktop_path=os.path.normpath(desktop) if desktop else "",
            ssh_host=str(_get("ssh_host", "SLEEPWALK_SSH_HOST", "")).strip(),
            ssh_user=str(_get("ssh_user", "SLEEPWALK_SSH_USER", "")).strip(),
            ssh_port=int(port_raw) if str(port_raw).strip() else 22,
            ssh_key=str(_get("ssh_key", "SLEEPWALK_SSH_KEY", "")).strip(),
            wol_command=str(_get("wol_command", "SLEEPWALK_WOL_COMMAND", "")).strip(),
            ssh_wait_timeout=int(wait_raw) if str(wait_raw).strip() else 90,
            inhibit_exec=str(_get("inhibit_exec", "SLEEPWALK_INHIBIT_EXEC", "inhibit-exec")).strip() or "inhibit-exec",
            allowlist=_parse_allowlist(_get("allowlist", "SLEEPWALK_ALLOWLIST", None)),
            replay_transport=overrides.get("replay_transport"),
            replay_target_root=overrides.get("replay_target_root"),
            ssh_wait_command=overrides.get("ssh_wait_command"),
            desktop_env_factory=overrides.get("desktop_env_factory"),
            work_root=overrides.get("work_root"),
            temp_dir=overrides.get("temp_dir"),
        )


def _make_hermes_classes():
    """Import Hermes environment bases lazily so overlay/replay stay stdlib-only."""
    from agent.terminal_env_provider import TerminalEnvironmentProvider
    from tools.environments.base import BaseEnvironment, EnvironmentConnectionError, get_sandbox_dir
    from tools.environments.base_output import _pipe_stdin, _popen_bash
    from tools.environments.local import LocalEnvironment, _make_run_env
    from tools.environments.remote_common import (
        bash_argv,
        client_env_with,
        load_hermes_env_vars,
        prepend_unset,
        resolve_passthrough_env,
    )
    from tools.environments.ssh import SSHEnvironment

    class InhibitedSSHEnvironment(SSHEnvironment):
        """SSHEnvironment that prefixes every remote bash invocation with ``inhibit-exec``."""

        def __init__(
            self,
            *,
            host: str,
            user: str,
            cwd: str,
            timeout: int = 60,
            port: int = 22,
            key_path: str = "",
            inhibit_exec: str = "inhibit-exec",
            persistent: bool = False,
            sync_files: bool = True,
        ) -> None:
            self._inhibit_exec = inhibit_exec
            super().__init__(
                host=host,
                user=user,
                cwd=cwd,
                timeout=timeout,
                port=port,
                key_path=key_path,
                persistent=persistent,
                sync_files=sync_files,
            )

        def _run_bash(
            self,
            cmd_string: str,
            *,
            login: bool = False,
            timeout: int = 120,
            stdin_data: str | None = None,
        ) -> subprocess.Popen:
            values, unset_names = resolve_passthrough_env(hermes_env_loader=load_hermes_env_vars)
            remote_argv = [
                shlex.quote(self._inhibit_exec),
                "--",
                *bash_argv(shlex.quote(prepend_unset(cmd_string, unset_names)), login),
            ]
            cmd = self._build_ssh_command(send_env=values) + remote_argv
            client_env = client_env_with(values)
            return _popen_bash(cmd, stdin_data, env=client_env) if client_env is not None else _popen_bash(cmd, stdin_data)

    class SleepwalkEnvironment(LocalEnvironment):
        """Two-phase environment: Pi bwrap overlay -> one-way transition to inhibited desktop SSH."""

        # Confined bwrap overlay in Pi phase and remote desktop afterwards: file tools MUST go
        # through execute(), never directly touching the Pi host filesystem.
        uses_host_filesystem = False
        is_local = False
        cleanup_stops_processes = False
        _passwordless_sudo_probe_supported = False

        def __init__(
            self,
            config: SleepwalkConfig,
            *,
            cwd: str = "",
            timeout: int = 60,
            task_id: str = "default",
            env: dict[str, str] | None = None,
        ) -> None:
            self._config = config
            self.task_id = task_id
            self._phase = "pi"
            self._desktop_env: BaseEnvironment | None = None
            self._transition_lock = threading.Lock()
            self._secret_handoff = None
            self._owns_temp_dir = False

            initial_cwd = self._normalize_initial_cwd(cwd)
            if config.temp_dir:
                self._session_temp_dir = os.path.normpath(str(config.temp_dir))
                os.makedirs(self._session_temp_dir, exist_ok=True)
            else:
                # Portable path under /tmp so a background command spawned across the Pi->desktop
                # transition can mkdir/write the same temp_dir on both hosts regardless of username.
                self._session_temp_dir = tempfile.mkdtemp(prefix="hermes-sleepwalk-")
                self._owns_temp_dir = True

            # Skip LocalEnvironment.__init__ so we don't anchor cwd to the Pi host or run a
            # host login shell that would source Pi dotfiles and overwrite the allowlist PATH.
            BaseEnvironment.__init__(self, cwd=initial_cwd, timeout=timeout, env=env, persist_env=False)
            self._snapshot_ready = False
            self._prefer_nonlogin = True

            work_root = config.work_root or str(get_sandbox_dir() / f"sleepwalk-{self._session_id}")
            self._overlay = OverlaySession(
                mirror_dir=config.mirror_dir,
                desktop_path=config.desktop_path,
                work_root=work_root,
                allowlist=config.allowlist,
                temp_dir=self._session_temp_dir,
            )

        @property
        def phase(self) -> str:
            return self._phase

        @property
        def desktop_env(self) -> BaseEnvironment | None:
            return self._desktop_env

        def _normalize_initial_cwd(self, cwd: str) -> str:
            desktop = self._config.desktop_path
            if not cwd or cwd == "~":
                return desktop
            if os.path.isabs(cwd):
                norm = os.path.normpath(cwd)
                if norm == desktop or norm.startswith(desktop + "/"):
                    return norm
                return desktop
            return os.path.normpath(os.path.join(desktop, cwd))

        def get_temp_dir(self) -> str:
            if self._desktop_env is not None:
                return self._desktop_env.get_temp_dir()
            return self._session_temp_dir

        def _secret_dump_args(self) -> dict:
            return {}

        def _usable_cwd(self, cwd: str) -> tuple[str, dict | None]:
            if self._desktop_env is not None:
                return self._desktop_env._usable_cwd(cwd)
            # Desktop paths live inside the overlay namespace, not on the Pi host.
            return cwd, None

        def _parse_cwd_marker(self, result: dict) -> None:
            # Never reject cwd_observed with host os.path.isdir().
            BaseEnvironment._parse_cwd_marker(self, result)

        def _run_bash(
            self,
            cmd_string: str,
            *,
            login: bool = False,
            timeout: int = 120,
            stdin_data: str | None = None,
        ) -> subprocess.Popen:
            run_env = _make_run_env(self.env)
            prepared: OverlayCommand = self._overlay.prepare_command(
                cmd_string,
                cwd=self._config.desktop_path,
                base_env=run_env,
            )
            try:
                proc = subprocess.Popen(
                    prepared.argv,
                    text=True,
                    env=prepared.env,
                    encoding="utf-8",
                    errors="replace",
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
                    start_new_session=True,
                )
            except BaseException:
                rmtree_force(prepared.cmd_dir)
                raise
            proc._sleepwalk_cmd = prepared  # type: ignore[attr-defined]
            proc._hermes_owned_pgid = proc._hermes_pgid = proc.pid  # type: ignore[attr-defined]
            with contextlib.suppress(Exception):
                from hermes_cli.process_identity import own_process_groups
                own_process_groups([proc.pid])
            with contextlib.suppress(Exception):
                from gateway.status import get_process_start_time
                proc._hermes_pgid_start = get_process_start_time(proc.pid)  # type: ignore[attr-defined]
            if stdin_data is not None:
                _pipe_stdin(proc, stdin_data)
            return proc

        def _wait_for_process(self, proc, *args, **kwargs) -> dict:
            result = super()._wait_for_process(proc, *args, **kwargs)
            prepared: OverlayCommand | None = getattr(proc, "_sleepwalk_cmd", None)
            if prepared is not None:
                proc._sleepwalk_cmd = None  # type: ignore[attr-defined]
                rc = int(result.get("returncode") or 0)
                needs_desktop, missing = self._overlay.finish_command(prepared, rc)
                result["_sleepwalk_needs_desktop"] = needs_desktop
                result["_sleepwalk_missing"] = missing
            return result

        def _run_wol(self) -> None:
            wol_cmd = self._config.wol_command
            if not wol_cmd:
                return
            logger.info("sleepwalk: waking desktop via WoL command")
            res = subprocess.run(
                wol_cmd,
                shell=isinstance(wol_cmd, str),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
                check=False,
            )
            if res.returncode != 0:
                detail = res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}"
                raise EnvironmentConnectionError(
                    f"WoL command failed: {detail}",
                    retry_hint="Verify sleepwalk wol_command configuration and network connectivity.",
                )

        def _wait_for_ssh(self) -> None:
            timeout_s = max(1, int(self._config.ssh_wait_timeout))
            deadline = time.monotonic() + timeout_s
            custom_wait = self._config.ssh_wait_command
            if custom_wait is not None:
                probe_cmd = custom_wait
                use_shell = isinstance(custom_wait, str)
            else:
                probe_cmd = [*self._config.ssh_base_args(connect_timeout=3), "true"]
                use_shell = False

            last_err = ""
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise EnvironmentConnectionError(
                        f"Desktop did not answer SSH within {timeout_s}s ({last_err or 'timed out'})",
                        retry_hint="Check that the desktop woke up and sshd is reachable.",
                    )
                try:
                    res = subprocess.run(
                        probe_cmd,
                        shell=use_shell,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        timeout=min(10.0, max(1.0, remaining)),
                        check=False,
                    )
                    if res.returncode == 0:
                        return
                    last_err = res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}"
                except subprocess.TimeoutExpired:
                    last_err = "ssh probe timed out"
                sleep_s = min(1.0, max(0.0, deadline - time.monotonic()))
                if sleep_s > 0:
                    time.sleep(sleep_s)

        def _create_desktop_env(self) -> BaseEnvironment:
            if self._config.desktop_env_factory is not None:
                return self._config.desktop_env_factory(self._config, self.cwd, self.timeout)
            host, user = self._config.resolved_ssh_target
            return InhibitedSSHEnvironment(
                host=host,
                user=user,
                port=self._config.ssh_port,
                key_path=self._config.ssh_key,
                cwd=self.cwd,
                timeout=self.timeout,
                inhibit_exec=self._config.inhibit_exec,
                persistent=False,
            )

        def _transition_to_desktop(self, *, reason: str) -> str | None:
            """One-way Pi -> desktop transition: WoL, wait for SSH, replay, switch.

            Returns ``None`` on success or a human-readable conflict message if replay aborted.
            """
            with self._transition_lock:
                if self._desktop_env is not None:
                    return None
                logger.info("sleepwalk: transitioning to desktop (%s)", reason)
                self._run_wol()
                self._wait_for_ssh()

                replay_res: ReplayResult = replay_session(
                    self._config.mirror_dir,
                    self._overlay.session_upper,
                    self._config.effective_replay_target(),
                    transport=self._config.effective_replay_transport(),
                )
                if not replay_res.ok:
                    logger.warning("sleepwalk: %s", replay_res.format_conflicts())
                    return replay_res.format_conflicts()

                desktop = self._create_desktop_env()
                self._desktop_env = desktop
                self._phase = "desktop"
                with contextlib.suppress(Exception):
                    self._overlay.cleanup()
                return None

        def _delegate_execute(self, command: str, cwd: str, **kwargs: Any) -> dict:
            assert self._desktop_env is not None
            result = self._desktop_env.execute(command, cwd=cwd or self.cwd, **kwargs)
            self.cwd = self._desktop_env.cwd
            return result

        def execute(
            self,
            command: str,
            cwd: str = "",
            *,
            timeout: int | None = None,
            stdin_data: str | None = None,
            rewrite_compound_background: bool = True,
            bounded_capture: bool = False,
            yield_handler: Callable | None = None,
            allow_cwd_fallback: bool = False,
        ) -> dict:
            exec_kwargs: dict[str, Any] = dict(
                timeout=timeout,
                stdin_data=stdin_data,
                rewrite_compound_background=rewrite_compound_background,
                bounded_capture=bounded_capture,
                yield_handler=yield_handler,
                allow_cwd_fallback=allow_cwd_fallback,
            )

            if self._desktop_env is not None:
                return self._delegate_execute(command, cwd, **exec_kwargs)

            if is_background_command(command):
                conflict = self._transition_to_desktop(reason="background command")
                if conflict is not None:
                    return {"output": conflict, "returncode": 1}
                return self._delegate_execute(command, cwd, **exec_kwargs)

            prev_cwd = self.cwd
            result = super().execute(command, cwd=cwd, **exec_kwargs)
            needs_desktop = bool(result.pop("_sleepwalk_needs_desktop", False))
            missing = result.pop("_sleepwalk_missing", [])

            if not needs_desktop:
                return result

            # Discard any cwd drift from the discarded sandbox command before re-running on desktop.
            self.cwd = prev_cwd
            reason = f"missing command(s): {', '.join(missing)}" if missing else "exit 127"
            conflict = self._transition_to_desktop(reason=reason)
            if conflict is not None:
                return {"output": conflict, "returncode": 1}
            return self._delegate_execute(command, cwd, **exec_kwargs)

        def cleanup(self) -> None:
            if self._desktop_env is not None:
                self._desktop_env.cleanup()
            with contextlib.suppress(Exception):
                self._overlay.cleanup()
            super().cleanup()
            if self._owns_temp_dir:
                rmtree_force(self._session_temp_dir)

    class SleepwalkProvider(TerminalEnvironmentProvider):
        name = "sleepwalk"
        display_name = "Sleepwalk (Pi -> Desktop)"
        is_remote = True
        is_container = False

        def __init__(self, ctx: Any = None, config_overrides: dict[str, Any] | None = None) -> None:
            self._ctx = ctx
            self._overrides = config_overrides or {}

        def _load_config(self) -> SleepwalkConfig:
            return SleepwalkConfig.from_sources(self._ctx, self._overrides)

        @property
        def description(self) -> str:
            return "Run lightweight commands in a bwrap overlay on the Pi; wake desktop via WoL and hand off to SSH on demand."

        @property
        def default_cwd(self) -> str | None:
            cfg = self._load_config()
            return cfg.desktop_path or None

        @property
        def env_description(self) -> str:
            return "a Sleepwalk Pi-to-desktop Linux environment"

        def is_available(self) -> bool:
            if not shutil.which("bwrap"):
                return False
            cfg = self._load_config()
            return bool(cfg.mirror_dir and os.path.isdir(cfg.mirror_dir) and cfg.desktop_path and cfg.ssh_host)

        def check_requirements(self, config: dict[str, Any]) -> bool:
            if not shutil.which("bwrap"):
                logger.error("sleepwalk: bwrap is not installed or not on PATH")
                return False
            cfg = self._load_config()
            if not cfg.mirror_dir or not os.path.isdir(cfg.mirror_dir):
                logger.error("sleepwalk: mirror_dir %r does not exist", cfg.mirror_dir)
                return False
            if not cfg.desktop_path or not os.path.isabs(cfg.desktop_path):
                logger.error("sleepwalk: desktop_path %r must be an absolute path", cfg.desktop_path)
                return False
            if not cfg.ssh_host:
                logger.error("sleepwalk: ssh_host is not configured")
                return False
            return True

        def create_environment(
            self,
            *,
            cwd: str,
            timeout: int,
            task_id: str = "default",
            image: str | None = None,
            container_config: dict[str, Any] | None = None,
            **kwargs: Any,
        ) -> SleepwalkEnvironment:
            cfg = self._load_config()
            return SleepwalkEnvironment(cfg, cwd=cwd, timeout=timeout, task_id=task_id)

    return InhibitedSSHEnvironment, SleepwalkEnvironment, SleepwalkProvider


def get_hermes_classes():
    """Return ``(InhibitedSSHEnvironment, SleepwalkEnvironment, SleepwalkProvider)``."""
    return _make_hermes_classes()


def register(ctx: Any) -> None:
    """Hermes plugin entry point."""
    _, _, SleepwalkProvider = _make_hermes_classes()
    ctx.register_terminal_environment_provider(SleepwalkProvider(ctx))
