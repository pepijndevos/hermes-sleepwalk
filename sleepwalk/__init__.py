"""Hermes terminal backend: read-write overlay on the Pi's Syncthing mirror, WoL + inhibited SSH on desktop."""

from __future__ import annotations

import contextlib
import fnmatch
import getpass
import logging
import os
import re
import shlex
import shutil
import socket
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests

from agent.terminal_env_provider import TerminalEnvironmentProvider
from pm.user_facing import user_facing_path
from tools.environments.base import BaseEnvironment, EnvironmentConnectionError
from tools.environments.base_output import _popen_bash
from tools.environments.ssh import SSHEnvironment

logger = logging.getLogger(__name__)

_BG_RE = re.compile(r"\bnohup\b.*hermes_bg_")
_NAME_RE = re.compile(r"[A-Za-z0-9._+\[-]+")
try:  # Hermes ships PyYAML in some installs and only ruamel.yaml in others
    from yaml import safe_load as _yaml_load
except ImportError:
    from ruamel.yaml import YAML
    _yaml_load = YAML(typ="safe").load
_SCHEMA = _yaml_load(Path(__file__).with_name("plugin.yaml").read_text(encoding="utf-8"))["config_schema"]

_BASH_ENV = """\
_sw_cnf() { printf '1\\n' >> "$_SW_CNF" 2>/dev/null || true; }
command_not_found_handle() {
  _sw_cnf
  printf 'bash: %s: command not found\\n' "$1" >&2
  return 127
}
command() { builtin command "$@" && return; local rc=$?; [[ ${1-} == -*[vV]* ]] && _sw_cnf; return $rc; }
type() { builtin type "$@" && return; local rc=$?; _sw_cnf; return $rc; }
hash() { builtin hash "$@" && return; local rc=$?; _sw_cnf; return $rc; }
which() { builtin command which "$@" && return; local rc=$?; _sw_cnf; return $rc; }
# env/timeout/xargs exit 127 when the program they run is missing; find -exec only prints an error.
_sw_127() { builtin command "$@" && return; local rc=$?; ((rc == 127)) && _sw_cnf; return $rc; }
env() { _sw_127 env "$@"; }
timeout() { _sw_127 timeout "$@"; }
xargs() { _sw_127 xargs "$@"; }
find() {
  local a x=
  for a; do
    [[ $x && $a != */* ]] && ! builtin type -P -- "$a" >/dev/null && _sw_cnf
    case $a in -exec|-execdir|-ok|-okdir) x=1 ;; *) x= ;; esac
  done
  builtin command find "$@"
}
export -f _sw_cnf command_not_found_handle command type hash which _sw_127 env timeout xargs find
"""
# One tiny executable per stubbed name, symlinked into the stub dir that comes first on PATH. It
# records the not-found flag exactly like _sw_cnf, so a subprocess that execs the name through PATH
# (pip calling gcc, make calling cc) trips the desktop wake too, not just bash noticing a missing
# command; it says what happened and exits 127 like a command that isn't there.
_SW_STUB = """#!/bin/sh
printf '1\\n' >> "$_SW_CNF" 2>/dev/null || true
printf '%s: not run on the Pi\\n' "$(basename "$0")" >&2
exit 127
"""
# Runs as pid 1 of a fresh pid + private mount namespace: join the command's memory cgroup (writing
# 0 moves the writer itself; children inherit), mount the overlay at the mount point, make the
# mirror itself read-only (direct writes get EROFS; the overlay keeps its lower dir), then exec the
# wrapped command. Arguments: mount binary, overlay options, mount point, mirror_dir, command,
# cgroup ("" = no memory limit). Failing to join the cgroup exits 126, which wakes the desktop.
_NS_SCRIPT = (
    'if [ -n "$6" ]; then echo 0 > "$6"/cgroup.procs || '
    '{ echo "sleepwalk: cannot join memory cgroup $6" >&2; exit 126; }; fi; '
    '"$1" -t overlay overlay -o "$2" "$3" && "$1" -o bind "$4" "$4" && "$1" -o bind,remount,ro "$4" '
    '&& exec /bin/bash --noprofile --norc -c "$5"'
)


class _NeedsDesktop(Exception):
    """A Pi command missed a tool: its changes are discarded and it runs on the desktop instead."""


class _DesktopAsleep(Exception):
    """The desktop slept mid-session; the PiEnvironment owning it may take the command back.

    Carries the desktop that raised it: by the time the catch runs, another command may have
    switched to a new desktop, and only the desktop that actually slept may be detached.
    """

    def __init__(self, desktop: "DesktopEnvironment") -> None:
        super().__init__(desktop)
        self.desktop = desktop


def _shared_mount(path: str) -> bool:
    """Whether the mount holding `path` propagates mounts to peers (mountinfo optional field)."""
    best, shared = "", False
    with open("/proc/self/mountinfo", encoding="utf-8") as f:
        for line in f:
            fields = line.split(" - ")[0].split()
            point = fields[4].encode().decode("unicode_escape")
            if Path(os.path.realpath(path)).is_relative_to(point) and len(point) >= len(best):
                best, shared = point, any(x.startswith("shared:") for x in fields[6:])
    return shared


def _load_cfg(ctx: Any = None) -> dict[str, Any]:
    def get(key: str, default: Any) -> Any:
        val = os.getenv(f"SLEEPWALK_{key.upper()}")
        if val in (None, "") and ctx is not None:
            with contextlib.suppress(Exception):
                val = ctx.get_config(key, None)
        return default if val in (None, "") else val

    cfg = {k: get(k, spec.get("default", "")) for k, spec in _SCHEMA.items()}
    for key, val in cfg.items():
        cfg[key] = int(val) if _SCHEMA[key]["type"] == "int" else str(val).strip()
    for key in ("mirror_dir", "work_dir", "ssh_key"):
        cfg[key] = os.path.expanduser(cfg[key])
    for key in ("desktop_path", "pi_home"):
        cfg[key] = cfg[key] and os.path.normpath(os.path.expanduser(cfg[key]))
    cfg["pi_home"] = cfg["pi_home"] or os.path.dirname(cfg["desktop_path"])
    cfg["syncthing_url"] = cfg["syncthing_url"].rstrip("/")
    if "@" in cfg["ssh_host"] and not cfg["ssh_user"]:
        cfg["ssh_user"], cfg["ssh_host"] = cfg["ssh_host"].split("@", 1)
    cfg["ssh_user"] = cfg["ssh_user"] or getpass.getuser()
    cfg["stubs"] = cfg["stubs"].replace(",", " ").split()
    return cfg


def _ssh_up(cfg: dict[str, Any], timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((cfg["ssh_host"], cfg["ssh_port"]), timeout=timeout):
            return True
    except OSError:
        return False


def _ensure_awake(cfg: dict[str, Any], task_id: str, why: str) -> bool:
    """Wake the desktop unless its SSH port already answers; returns whether it had to.
    Every wake is logged with the session and the reason: a PC that wakes for no visible
    reason is otherwise impossible to trace back."""
    if _ssh_up(cfg):
        return False
    logger.info("sleepwalk: waking the desktop for task %s: %s", task_id or "?", why)
    if cfg["wol_command"]:
        res = subprocess.run(cfg["wol_command"], shell=True, capture_output=True, text=True, timeout=30)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout).strip() or res.returncode
            raise EnvironmentConnectionError(f"WoL failed: {detail}")
    deadline = time.monotonic() + max(1, cfg["ssh_wait_timeout"])
    while (left := deadline - time.monotonic()) > 0:
        if _ssh_up(cfg, min(1.0, max(0.1, left))):
            return True
        time.sleep(0.2)
    raise EnvironmentConnectionError(
        f"SSH {cfg['ssh_host']}:{cfg['ssh_port']} unreachable after {cfg['ssh_wait_timeout']}s"
    )


def _syncthing(cfg: dict[str, Any], path: str, method: str = "GET", timeout: float = 10, **params: Any) -> dict:
    """Call the Syncthing REST API; every failure (connection, HTTP status, bad JSON) is an OSError."""
    resp = requests.request(
        method, cfg["syncthing_url"] + path, params={"folder": cfg["syncthing_folder"], **params},
        headers={"X-API-Key": cfg["syncthing_api_key"]}, timeout=timeout,
    )
    resp.raise_for_status()
    return resp.json() if resp.content.strip() else {}


def _check_desktop_device(cfg: dict[str, Any]) -> None:
    dev, folder = cfg["desktop_device_id"], cfg["syncthing_folder"]
    if dev == _syncthing(cfg, "/rest/system/status")["myID"]:
        raise EnvironmentConnectionError(f"desktop_device_id {dev} is the Pi's own Syncthing ID; set the desktop's ID")
    shared = _syncthing(cfg, f"/rest/config/folders/{quote(folder, safe='')}")["devices"]
    if dev not in {d["deviceID"] for d in shared}:
        raise EnvironmentConnectionError(f"desktop_device_id {dev} is not a device of Syncthing folder {folder!r}")


def _wait_desktop_synced(cfg: dict[str, Any]) -> None:
    """Pi->desktop barrier: the desktop device must have everything the Pi's Syncthing has."""
    deadline = time.monotonic() + cfg["sync_wait_timeout"]
    while True:
        try:
            _check_desktop_device(cfg)  # completion for the Pi's own ID is always 100: never accept it
            c = _syncthing(cfg, "/rest/db/completion", device=cfg["desktop_device_id"])
            if c["completion"] == 100 and c["needItems"] == 0 and c.get("needDeletes", 0) == 0:
                return
            state = f"completion {c['completion']}%, {c['needItems']} items, {c.get('needDeletes', 0)} deletes pending"
        except (OSError, KeyError) as e:
            state = f"Syncthing API error: {e}"
        if time.monotonic() >= deadline:
            raise EnvironmentConnectionError(
                f"Desktop not in sync with the Pi mirror after {cfg['sync_wait_timeout']}s ({state}); "
                "refusing to run on a stale desktop"
            )
        time.sleep(1)


def _isdir(path: str) -> bool:
    return os.path.isdir(path) and not os.path.islink(path)


def _rmtree(path: Path | str, ignore_errors: bool = True) -> None:
    """shutil.rmtree that also gets through read-only and mode-000 dirs (overlayfs' work/work is one)."""
    with contextlib.suppress(OSError):
        os.chmod(path, 0o700)
        for root, dirs, _ in os.walk(path):
            for entry in (os.path.join(root, d) for d in dirs):
                if not os.path.islink(entry):
                    os.chmod(entry, 0o700)
    shutil.rmtree(path, ignore_errors=ignore_errors)


def _remove(path: str) -> None:
    if _isdir(path):
        _rmtree(path, ignore_errors=False)
    elif os.path.lexists(path):
        os.unlink(path)


def _opaque(path: str) -> bool:
    for ns in ("trusted", "user"):  # user.* when the overlay was mounted unprivileged (userxattr)
        with contextlib.suppress(OSError):
            if os.getxattr(path, f"{ns}.overlay.opaque", follow_symlinks=False) == b"y":
                return True
    return False


def _set_meta(path: str, st: os.stat_result) -> None:
    if not stat.S_ISLNK(st.st_mode):
        os.chmod(path, stat.S_IMODE(st.st_mode))
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns), follow_symlinks=False)


def _install(tmp: str, dst: str) -> None:
    """Put the finished *tmp* at *dst*; a dir on either side is swapped in via a temp name, then removed."""
    if not (os.path.lexists(dst) and (_isdir(tmp) or _isdir(dst))):
        os.replace(tmp, dst)
        return
    old = tmp[:-4] + "-old.tmp"
    os.rename(dst, old)
    try:
        os.rename(tmp, dst)
    except OSError:
        os.rename(old, dst)
        raise
    _remove(old)


def _commit(upper: str, lower: str, changed: list[str]) -> None:
    """Apply an overlay upper dir onto its lower dir; append the top-most changed lower paths to *changed*.

    New content is built under a Syncthing temp name next to the target and then renamed over it, so a
    failure leaves every path either old or new. Dir modes are set after their children (read-only dirs)."""
    for entry in list(os.scandir(upper)):
        src, dst, st = entry.path, os.path.join(lower, entry.name), entry.stat(follow_symlinks=False)
        kind = stat.S_IFMT(st.st_mode)
        if kind == stat.S_IFCHR and st.st_rdev == 0:  # whiteout
            changed.append(dst)
            _remove(dst)
        elif kind == stat.S_IFDIR and _isdir(dst) and not _opaque(src):  # merge
            below = changed
            if stat.S_IMODE(os.stat(dst).st_mode) != stat.S_IMODE(st.st_mode):
                changed.append(dst)
                below = []  # covered by dst
            if not os.access(dst, os.W_OK | os.X_OK):
                os.chmod(dst, 0o700)
            _commit(src, dst, below)
            _set_meta(dst, st)
        elif kind in (stat.S_IFDIR, stat.S_IFREG, stat.S_IFLNK):  # Syncthing doesn't sync other types either
            changed.append(dst)
            # Syncthing never scans or syncs ".syncthing.*.tmp" names (its own temp files).
            tmp = os.path.join(lower, f".syncthing.sw-{uuid.uuid4().hex}.tmp")
            try:
                if kind == stat.S_IFDIR:
                    os.mkdir(tmp, 0o700)
                    _commit(src, tmp, [])
                elif kind == stat.S_IFLNK:
                    os.symlink(os.readlink(src), tmp)
                else:
                    shutil.copyfile(src, tmp)
                _set_meta(tmp, st)
                _install(tmp, dst)
            finally:
                with contextlib.suppress(OSError):
                    _remove(tmp)  # gone already unless something failed


class DesktopEnvironment(SSHEnvironment):
    # sshd exports these into every login session, and CLIs like agy switch to remote behaviour
    # (dropping the keyring) when they see them. They are cleared for every desktop command:
    # `env -u` in front of the remote command — before inhibit-exec and the login profile run —
    # and the snapshot bootstrap rides the same command, so they never enter the snapshot either.
    _SSH_SESSION_VARS = "SSH_CONNECTION SSH_CLIENT SSH_TTY"

    def __init__(self, cfg: dict[str, Any], cwd: str, timeout: int, fall_back: bool = False,
                 task_id: str = "") -> None:
        self._cfg = cfg
        self._task_id = task_id
        self._wake_lock = threading.Lock()
        self._synced = False
        # Set only by PiEnvironment._switch: its owner may take the session back when we sleep, so a
        # dead desktop is reported instead of woken. A standalone one must still wake.
        self._fall_back = fall_back
        # Only a standalone desktop (born with the desktop awake) tells the agent so; a desktop the
        # Pi session switched to is announced by PiEnvironment._run_desktop instead.
        self._note: str | None = None if fall_back else "[PC awake, running on the PC]"
        # probe_only gives this instance its own ControlPath (upstream's probe mechanism), so its
        # cleanup() — explicit, or from __del__ once the session has moved on — can only ever close
        # its own sockets, never the master a successor desktop shares at the deterministic
        # user@host:port path; the socket path is set before _establish_connection() runs, so that
        # effect is unaffected by the snapshot restored below. The other probe_only effects are
        # moot: sync_files is already off, and the early return also skips init_session() — so a
        # detachable desktop's snapshot is restored explicitly right after construction (one extra
        # SSH round-trip on the switch, as before probe_only), keeping shell parity with a
        # standalone desktop, whose commands source the snapshot instead of running under
        # `bash -l -c` per command. A standalone desktop keeps the shared path: it is never
        # detached mid-session, so its cleanup at session end is the intended master release.
        super().__init__(
            host=cfg["ssh_host"], user=cfg["ssh_user"], cwd=cwd, timeout=timeout,
            port=cfg["ssh_port"], key_path=cfg["ssh_key"], sync_files=False, persistent=False,
            probe_only=fall_back,
        )
        if fall_back:
            self.init_session()

    def _build_ssh_command(self, extra_args=None, send_env=()):
        keepalive = ["-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2"]
        cmd = super()._build_ssh_command(extra_args=[*keepalive, *(extra_args or ())], send_env=send_env)
        names = self._SSH_SESSION_VARS.split()
        return [*cmd, "env", *[a for n in names for a in ("-u", n)],
                shlex.quote(self._cfg["inhibit_exec"]), "--"]

    def execute(self, command: str, cwd: str = "", **kwargs: Any) -> dict:
        res = super().execute(command, cwd=cwd, **kwargs)
        # Only the terminal tool sets bounded_capture; file-op probes must not see the note,
        # their sentinel parsing needs a clean output.
        if self._note and kwargs.get("bounded_capture"):
            res["output"] = self._note + "\n" + res["output"]
            self._note = None
        return res

    def _before_execute(self) -> None:
        with self._wake_lock:
            try:
                dead = self._run_ssh("true", timeout=15).returncode == 255
            except subprocess.TimeoutExpired:
                dead = True
            if dead:
                self._synced = False  # a failed barrier is retried before every later command
                for sock in self._control_sockets():
                    with contextlib.suppress(OSError):
                        sock.unlink()
                # Both probes must agree before calling it asleep: the SSH one above and a fresh TCP
                # one, so a transient blip does not hand the session back to a desktop that is awake.
                if self._fall_back and not _ssh_up(self._cfg):
                    raise _DesktopAsleep(self)
                if _ensure_awake(self._cfg, self._task_id, "the PC fell asleep under a PC-born session"):
                    self._note = "[PC was asleep, woken to run this]"
            if not self._synced:
                _wait_desktop_synced(self._cfg)
                self._synced = True


class PiEnvironment(BaseEnvironment):
    """Runs commands on the Pi over the Syncthing mirror, delegating to the desktop when one needs it.

    Phase state lives in two places and nowhere else: ``_desktop`` (None = on the Pi, set = on the
    desktop) and ``_gen``, bumped on every transition. The legal transitions are Pi -> Desktop
    (``_switch``, waking via WoL) and Desktop -> Pi (``_detach_desktop``, once the desktop is found
    asleep and the command can run here). Detach is identity-checked: a command that found the
    desktop asleep never clears a successor another command already switched to. ``_gen`` is not
    redundant with ``_desktop``: that cannot tell "never left the Pi" from "left and came back",
    and a command spawned before a transition must not commit its overlay afterwards, or it
    overwrites what the other phase wrote.
    """

    cleanup_stops_processes = False

    def __init__(self, cfg: dict[str, Any], cwd: str, timeout: int, task_id: str = "") -> None:
        self._cfg = cfg
        self._task_id = task_id
        self._desktop: DesktopEnvironment | None = None
        self._lock = threading.RLock()
        self._commit_lock = threading.Lock()  # concurrent commands: one commit at a time
        self._unscanned: set[str] = set()
        self._gen = 0  # bumped on every phase transition; see the class docstring

        # The overlay mounts directly at desktop_path — the desktop's real path — so Pi commands see
        # the desktop's paths (docs/coherent-paths.md). A leftover pre-migration symlink is refused
        # loudly instead of being mounted through.
        desktop = cfg["desktop_path"]
        if os.path.islink(desktop) or (os.path.lexists(desktop) and not _isdir(desktop)):
            raise EnvironmentConnectionError(
                f"desktop_path {desktop} must be a directory, not a symlink or file")
        os.makedirs(desktop, exist_ok=True)

        # HOME (git/gh config and credentials) is container-local: never inside the synced tree.
        home, mirror = cfg["pi_home"], cfg["mirror_dir"]
        if any(Path(h).is_relative_to(t) for h in (home, os.path.realpath(home))
               for t in (desktop, mirror, os.path.realpath(mirror))):
            raise EnvironmentConnectionError(f"pi_home {home} is inside the synced tree")
        os.makedirs(home, exist_ok=True)

        # Every Pi command gets its own memory cgroup; an OOM kill recorded there wakes the desktop.
        # A limit without a usable cgroup would run commands unlimited and unnoticed, so refuse:
        # a plain directory would silently get regular files instead of limits.
        self._memory_max = "" if cfg["memory_max"] == "0" else cfg["memory_max"]
        if self._memory_max:
            cg = Path(cfg["cgroup"])
            if not cg.is_dir() or not os.access(cg, os.W_OK | os.X_OK):
                raise EnvironmentConnectionError(
                    f"memory_max {self._memory_max} is set but the memory cgroup {cg} does not exist or "
                    f"is not writable; run the HA add-on setup for it or set memory_max to 0")
            try:
                controllers = (cg / "cgroup.subtree_control").read_text(encoding="utf-8").split()
            except OSError:
                controllers = []
            if "memory" not in controllers:
                raise EnvironmentConnectionError(
                    f"memory_max {self._memory_max} is set but {cg}/cgroup.subtree_control does not "
                    f"enable the memory controller for its children; run the HA add-on setup for it "
                    f"or set memory_max to 0")

        self._work_root = Path(tempfile.mkdtemp(prefix="sleepwalk-", dir=cfg["work_dir"] or None))
        cwd = os.path.normpath(os.path.join(desktop, "" if cwd == "~" else cwd or ""))
        super().__init__(cwd=cwd if Path(cwd).is_relative_to(desktop) else desktop, timeout=timeout, persist_env=False)

        bin_dir, env_sh = self._work_root / "bin", self._work_root / "env.sh"
        bin_dir.mkdir()
        env_sh.write_text(_BASH_ENV, encoding="utf-8")
        self._install_stubs(bin_dir, cfg["stubs"])

        # As root, `--propagation private` remounts `/`, which a mount-scoped AppArmor profile
        # refuses. "unchanged" is just as private when the mounts we touch already are (true in a
        # Docker container); refuse loudly otherwise.
        self._unshare = [shutil.which("unshare") or "unshare", "--mount", "--propagation", "unchanged",
                         "--pid", "--fork", "--kill-child"]
        self._overlay_opts = "redirect_dir=off,metacopy=off"  # keep every change fully inside upper
        if os.geteuid() != 0:  # unprivileged: user namespace, user.* overlay xattrs
            self._unshare[1:1] = ["--map-root-user"]
            self._unshare[self._unshare.index("unchanged")] = "private"
            self._overlay_opts += ",userxattr"
        else:
            for p in (desktop, mirror):
                if _shared_mount(p):
                    raise EnvironmentConnectionError(f"{p} is on a shared mount; overlays would leak out")
        self._env = {
            # Like the stock local terminal: the system's tools before Hermes' managed copies.
            "PATH": f"{bin_dir}:{user_facing_path(os.environ.get('PATH', ''))}",
            # The base class's /tmp, deliberately: Hermes stages files under get_temp_dir() and
            # may run the next command on the desktop, so the path must exist on both sides.
            "HOME": home, "TMPDIR": self.get_temp_dir(),
            "LANG": os.environ.get("LANG", "C.UTF-8"), "BASH_ENV": str(env_sh),
        }
        self._note = (
            f"[PC unavailable, running on the Pi; exit 126/127/137 (OOM at {self._memory_max}) wakes it]"
            if self._memory_max else "[PC unavailable, running on the Pi; exit 126/127 wakes it]")

    def _install_stubs(self, bin_dir: Path, patterns: list[str]) -> None:
        """Symlink one stub executable per denied name into *bin_dir*, which comes first on PATH.

        Glob patterns are expanded against the names the PATH dirs actually hold; literal names are
        stubbed even when absent — cheap, future-proof. `ld*` is deliberately not a pattern, so the
        loader (`ldd`, `ld.so`) keeps working."""
        stub = self._work_root / "stub"
        stub.write_text(_SW_STUB, encoding="utf-8")
        stub.chmod(0o755)
        found: set[str] = set()
        for d in os.environ.get("PATH", "").split(":"):
            with contextlib.suppress(OSError):
                found.update(os.listdir(d))
        names: set[str] = set()
        for pattern in patterns:
            if any(c in pattern for c in "*?["):
                names.update(n for n in found if fnmatch.fnmatchcase(n, pattern))
            elif _NAME_RE.fullmatch(pattern) and pattern not in (".", ".."):
                names.add(pattern)
            else:
                raise EnvironmentConnectionError(f"invalid stub pattern {pattern!r}")
        for name in sorted(names):
            os.symlink(stub, bin_dir / name)

    def _run_bash(self, cmd_string: str, *, login: bool = False, timeout: int = 120, stdin_data: str | None = None):
        cmd_dir, mirror = Path(tempfile.mkdtemp(prefix="cmd-", dir=self._work_root)), self._cfg["mirror_dir"]
        upper, work = cmd_dir / "u", cmd_dir / "w"
        upper.mkdir()
        work.mkdir()
        cg = self._make_cgroup()
        argv = [
            *self._unshare, "--", "/bin/sh", "-c", _NS_SCRIPT, "sh", shutil.which("mount") or "/bin/mount",
            f"lowerdir={mirror},upperdir={upper},workdir={work},{self._overlay_opts}",
            self._cfg["desktop_path"], mirror, cmd_string, str(cg) if cg else "",
        ]
        # Capture the generation before the spawn: a transition landing between here and the
        # stamp would record the post-transition generation, and a command whose overlay
        # predates the transition could then commit over what the other phase wrote.
        # Plain read: the int attribute read is atomic, and the lock would only make this command
        # wait behind _switch's whole wake wait or _scan's Syncthing calls.
        gen = self._gen
        try:
            proc = _popen_bash(argv, stdin_data, env={**self._env, "_SW_CNF": str(cmd_dir / "cnf")})
        except OSError:
            if cg:  # the command never started: do not leave its cgroup behind
                with contextlib.suppress(OSError):
                    cg.rmdir()
            raise
        proc._sw_dir = cmd_dir
        proc._sw_gen = gen
        proc._sw_cg = cg
        return proc

    def _make_cgroup(self) -> Path | None:
        """The command's memory cgroup: a fresh dir under `cgroup` with the limits written. The
        namespace script moves the command into it (writing 0 to cgroup.procs); it is removed after
        the command, once its processes are gone."""
        if not self._memory_max:
            return None
        cg = Path(self._cfg["cgroup"]) / f"cmd-{uuid.uuid4().hex}"
        try:
            cg.mkdir()
            (cg / "memory.max").write_text(self._memory_max, encoding="utf-8")
            (cg / "memory.swap.max").write_text("0", encoding="utf-8")
        except OSError as e:
            with contextlib.suppress(OSError):
                cg.rmdir()
            raise EnvironmentConnectionError(f"setting up the memory cgroup {cg} failed: {e}") from e
        return cg

    def _wait_for_process(self, proc, *args, **kwargs) -> dict:
        try:
            res = super()._wait_for_process(proc, *args, **kwargs)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=2)
            rc = res["returncode"]
            if (oom := self._oom_kills(proc._sw_cg) if proc._sw_cg else 0):
                raise _NeedsDesktop  # an OOM kill wakes the desktop, even when the command exits 0
            if res.get("hermes_interrupted") or res.get("hermes_timed_out") or rc < 0:  # rc < 0: killed
                res["output"] += "\n[sleepwalk: command did not finish; its file changes were discarded]"
                return res
            # 126 broadly: not executable, wrong architecture, the wrapper's own failed `cd`.
            if (proc._sw_dir / "cnf").is_file() or rc in (126, 127):
                raise _NeedsDesktop
            changed: list[str] = []
            with self._commit_lock:  # _switch takes it too: no commit once the session is on the desktop
                if self._gen != proc._sw_gen or self._desktop is not None or _ssh_up(self._cfg):
                    res["output"] += ("\n[sleepwalk: the session moved to the desktop while this ran; "
                                      "its file changes were discarded — rerun it]")
                    return res
                error = None
                try:
                    _commit(str(proc._sw_dir / "u"), self._cfg["mirror_dir"], changed)
                except OSError as e:
                    error = e
                finally:
                    with self._lock:  # queued for the next scan, which a concurrent _switch flushes
                        self._unscanned.update(os.path.relpath(p, self._cfg["mirror_dir"]) for p in changed)
            if error:
                scan_error = self._scan()
                raise EnvironmentConnectionError(
                    f"Committing Pi changes to {self._cfg['mirror_dir']} failed ({error}); the command ran, but only "
                    f"some of its changes reached the mirror (each path is old or new){scan_error and '; ' + scan_error}"
                ) from error
            if changed and (scan_error := self._scan()):
                res["output"] += f"\n[sleepwalk: {scan_error}; retried before the next command]"
            return res
        finally:
            with contextlib.suppress(Exception):
                proc.stdout.close()  # the base closes it only on natural exit
            _rmtree(proc._sw_dir)
            if proc._sw_cg:
                self._drop_cgroup(proc._sw_cg)

    @staticmethod
    def _oom_kills(cg: Path) -> int:
        """OOM kills recorded for *cg* — the signal an OOM-killed command leaves behind: the shell
        around it may exit 0, but memory.events keeps the counter."""
        try:
            for line in (cg / "memory.events").read_text(encoding="utf-8").splitlines():
                if line.startswith("oom_kill "):
                    return int(line.split()[1])
        except OSError as e:
            logger.warning("sleepwalk: cannot read %s: %s", cg / "memory.events", e)
        except ValueError:
            pass
        return 0

    @staticmethod
    def _drop_cgroup(cg: Path) -> None:
        """Remove the command's cgroup once its processes are gone — they die with the pid
        namespace, asynchronously, and a cgroup with tasks cannot be removed. A leak is logged,
        not raised: the command's result stands."""
        for _ in range(10):
            with contextlib.suppress(OSError):
                cg.rmdir()
                return
            time.sleep(0.1)
        logger.warning("sleepwalk: memory cgroup %s outlived its command; left behind", cg)

    def _scan(self) -> str:
        """Announce committed mirror paths not yet scanned to Syncthing; returns the error."""
        with self._lock:
            subs = sorted(self._unscanned)
            try:
                for i in range(0, len(subs), 50):
                    _syncthing(self._cfg, "/rest/db/scan", "POST", timeout=600, sub=subs[i:i + 50])
            except OSError as e:
                return f"Syncthing scan failed ({e})"
            self._unscanned.clear()
            return ""

    def _why_not_pi(self) -> str:
        if _ssh_up(self._cfg):
            return "desktop is awake"  # never edit under a live desktop
        if scan_error := self._scan():
            return scan_error
        try:
            need = _syncthing(self._cfg, "/rest/db/status")["needTotalItems"]
        except (OSError, KeyError) as e:
            return f"Syncthing API unusable: {e}"
        return f"mirror still needs {need} items" if need else ""

    def _switch(self, why: str) -> DesktopEnvironment:
        # Lock order: _commit_lock, then _lock. Waits for an in-flight commit (its paths are then scanned
        # below); commits that finish later are discarded.
        with self._commit_lock, self._lock:
            if self._desktop is None:
                if scan_error := self._scan():
                    raise EnvironmentConnectionError(f"{scan_error}; not switching to a stale desktop")
                woke = _ensure_awake(self._cfg, self._task_id, why)
                self._desktop = DesktopEnvironment(
                    self._cfg, cwd=self.cwd, timeout=self.timeout, fall_back=True, task_id=self._task_id)
                self._gen += 1
                # Voids the Pi-phase note. Says who woke the PC: when it was up already, someone else did.
                self._note = ("[PC awoken, files synced, session continues on PC]" if woke
                              else "[PC awake, files synced, session continues on PC]")
            return self._desktop

    def _detach_desktop(self, desktop: DesktopEnvironment) -> None:
        """Hand the session back to the Pi after *desktop* — the one that raised `_DesktopAsleep` — slept.

        Identity-checked: by now another command may have switched to a new desktop, and clearing
        that one would tear down a session in use. No `cleanup()` call here, and none needed: the
        retired desktop was built with its own ControlPath (`probe_only`), so its `cleanup()` —
        whether called or later run by `__del__` when this command's handler drops the last
        reference — iterates only its own socket family, which it unlinked when it declared itself
        asleep. It can never name the shared `user@host:port` socket a successor rides, so the
        `ssh -O exit` it sends can only ever hit sockets no other session uses.
        """
        with self._commit_lock, self._lock:
            if self._desktop is not desktop:
                return  # a successor is serving other commands already; leave it and _gen alone
            self._desktop = None
            self._gen += 1  # a command spawned before this must not commit after it
            self._note = "[PC asleep, back on the Pi]"

    def _take_note(self, kwargs: dict[str, Any]) -> str | None:
        """The pending phase note, taken exactly once under the lock — only terminal-tool commands
        (bounded_capture) see it; file-op probes parse a clean output."""
        with self._lock:
            if kwargs.get("bounded_capture") and self._note:
                note, self._note = self._note, None
                return note
            return None

    def _can_return_cwd(self, cwd: str) -> bool:
        """Whether the session (and this command's) cwd can run on the Pi: both must normalise under
        `desktop_path` and exist in `mirror_dir`. Checked on the reverse transition only — in the Pi
        phase a cwd missing from the mirror legitimately fails its `cd` (exit 126) and wakes, which
        is the existing behaviour. Refusing leaves `self.cwd` untouched; `_switch` hands it on.
        """
        desktop, mirror = self._cfg["desktop_path"], self._cfg["mirror_dir"]
        for path in (self.cwd, cwd or self.cwd):
            p = os.path.normpath(path)
            if not os.path.isabs(p) or not Path(p).is_relative_to(desktop):
                return False
            if not os.path.isdir(os.path.join(mirror, os.path.relpath(p, desktop))):
                return False
        return True

    def execute(self, command: str, cwd: str = "", **kwargs: Any) -> dict:
        returning = False
        if self._desktop is not None:
            try:
                return self._run_desktop(command, cwd, **kwargs)
            except _DesktopAsleep as asleep:
                self._detach_desktop(asleep.desktop)  # fall through: the Pi decides whether it can take this command
                returning = self._desktop is None  # another command may have switched to a new desktop already
        # The cwd guard belongs to the reverse transition only: a desktop-phase `cd /tmp` carries over
        # into self.cwd, and on the Pi that directory is the Pi's real filesystem, outside the overlay.
        reason = ""  # stays empty only when another command already switched the session
        if self._desktop is None:
            if _BG_RE.search(command):
                reason = "background command"
            elif returning and not self._can_return_cwd(cwd):
                reason = "cwd outside the mirror"
            elif not (reason := self._why_not_pi()):
                try:
                    # A command handed to the background mid-run could not be committed: keep it foreground.
                    res = super().execute(command, cwd=cwd, **{**kwargs, "yield_handler": None})
                    if note := self._take_note(kwargs):
                        res["output"] = note + "\n" + res["output"]
                    return res
                except _NeedsDesktop:
                    reason = "command needs the desktop"
            logger.info("sleepwalk: switching to desktop: %s", reason)
        try:
            return self._run_desktop(command, cwd, reason, **kwargs)
        except _DesktopAsleep as asleep:
            # The desktop the session just switched to failed both probes: it went back to sleep
            # mid-handshake. That is a flap, not a sleep the Pi can take back — say so plainly
            # instead of letting the private exception reach Hermes.
            self._detach_desktop(asleep.desktop)
            raise EnvironmentConnectionError(
                "the desktop went back to sleep while the session switched to it; rerun the command"
            )

    def _run_desktop(self, command: str, cwd: str, why: str = "", **kwargs: Any) -> dict:
        desktop = self._switch(why)
        res = desktop.execute(command, cwd=cwd or self.cwd, **kwargs)
        self.cwd = desktop.cwd
        if note := self._take_note(kwargs):  # set by _switch under its lock: shown exactly once
            res["output"] = note + "\n" + res["output"]
        return res

    def cleanup(self) -> None:
        if self._desktop is not None:
            self._desktop.cleanup()
        _rmtree(self._work_root)


class SleepwalkProvider(TerminalEnvironmentProvider):
    name = "sleepwalk"
    display_name = "Sleepwalk (Pi -> Desktop)"
    description = "Overlay on the Pi's Syncthing mirror, committed back; wakes the desktop via WoL when needed."
    is_container = False

    def __init__(self, ctx: Any = None) -> None:
        self._ctx = ctx

    @property
    def default_cwd(self) -> str | None:
        return _load_cfg(self._ctx)["desktop_path"] or None

    def is_available(self) -> bool:
        c = _load_cfg(self._ctx)
        return bool(
            shutil.which("unshare") and shutil.which("mount") and os.path.isdir(c["mirror_dir"])
            and os.path.isabs(c["desktop_path"])
            and all(c[k] for k in ("ssh_host", "syncthing_url", "syncthing_api_key", "syncthing_folder", "desktop_device_id"))
        )

    def create_environment(self, *, cwd: str, timeout: int, task_id: str = "default", **kwargs: Any):
        cfg = _load_cfg(self._ctx)
        if _ssh_up(cfg):
            return DesktopEnvironment(cfg, cwd or cfg["desktop_path"], timeout, task_id=task_id)
        return PiEnvironment(cfg, cwd, timeout, task_id=task_id)


def register(ctx: Any) -> None:
    ctx.register_terminal_environment_provider(SleepwalkProvider(ctx))
