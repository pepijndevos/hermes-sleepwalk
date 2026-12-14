# hermes-sleepwalk

A small Hermes terminal backend plugin: run work on an always-on Pi in an overlay over a
Syncthing mirror of the desktop's workspace and commit the result back to the mirror; wake the
desktop (WoL) and switch to `inhibit-exec`-wrapped SSH when a command needs the desktop, the mirror
is stale, or a job goes to the background.

## How it works

1. **Phase at environment creation (no persisted state):** quick TCP connect to the desktop's SSH
   port. If it answers → **Desktop phase** directly; otherwise → **Pi phase**.
2. **Pi phase.** `uses_host_filesystem = False`, so Hermes' file tools go through `execute()` too.
   At start the plugin creates `overlay_mount` (with parents) and makes `desktop_path` a symlink to
   it (idempotent; if `desktop_path` exists as anything else, environment creation fails).
   Per command:
   - **Desktop awake?** TCP-probe the desktop's SSH port first; if it answers, switch (through the
     normal barrier, no WoL) so the Pi never edits the mirror under a live desktop.
   - **Stale check:** `GET /rest/db/status?folder=…`; if `needTotalItems > 0` the mirror is behind
     the desktop → switch (no local run). Syncthing unreachable or erroring counts as stale.
   - **Run:** `unshare --mount --propagation unchanged --pid --fork --kill-child` (as root; the
     container's AppArmor profile refuses `private`, which changes the propagation of `/`, so the
     plugin instead refuses to start if the mounts holding `overlay_mount`'s parent or
     `mirror_dir` are shared;
     unprivileged runs use `--map-root-user --propagation private`) mounts a plain
     overlayfs (lower = `mirror_dir`, fresh upper/work dirs under the Pi work root,
     `redirect_dir=off,metacopy=off`) at `overlay_mount`, which `desktop_path` points to, then
     bind-remounts `mirror_dir` read-only inside the namespace: direct writes to the mirror fail
     with `EROFS` (no switch; only the commit, outside the namespace, writes to it). The mount is private to the command, so
     neither the rest of the container nor Syncthing sees it; the pid namespace kills stray
     background jobs when the command exits. `PATH` is a directory of symlinks to the allowlisted
     system binaries (so e.g. `make`/`gcc` never put aarch64 artefacts into the tree). `HOME` is
     `pi_home`, a container-local dir outside the synced tree. Writes outside `desktop_path` and
     `mirror_dir` (including `HOME`) simply happen in the container and are never rolled back.
   - **Needs the desktop** (exit 127; exit 126 except the wrapper's own failed `cd`;
     `command_not_found_handle` or a missing-command `command -v`/`type`/`hash`/`which`, which also
     catches masked misses like `foo || true`; likewise `env`/`timeout`/`xargs` exiting 127 and
     `find -exec`/`-execdir`/`-ok`/`-okdir` naming a program that isn't on `PATH`): the upper dir
     is discarded and the command runs once on the desktop after the switch.
   - **Otherwise** (any other exit code, failing tests included) the upper dir is **committed**
     into `mirror_dir` under a commit lock (one commit at a time): whiteouts delete the lower
     path, opaque dirs replace the lower dir wholesale, files/symlinks/dirs are copied with mode and
     mtime. New content is built under a `.syncthing.*.tmp` name next to the target (Syncthing
     ignores those) and renamed over it, so each path is either old or new, never missing or
     truncated; dir modes are set after their children (read-only dirs). Then Syncthing is told exactly
     what changed: `POST /rest/db/scan?folder=…&sub=…` for each top-most changed path (no full
     rescan, no reliance on its watcher). A failed scan is reported in the output and retried
     before the next command and before any switch.
   - Interrupted, timed-out or signal-killed (negative exit code, e.g. Hermes' hard timeout) Pi
     commands are rolled back (upper discarded) and do not switch; the output gets a note that the
     command's file changes were discarded.
   - **Session moved on meanwhile:** a Pi command that finishes after the session switched to the
     desktop (a parallel command needed it), or while the desktop's SSH port answers, is not
     committed: its changes are discarded with a note to rerun it. The switch waits for an
     in-flight commit and scans it first, so no commit ever lands under a live desktop.
   - Hermes `background=true` commands switch immediately; a Pi command is never handed to the
     background mid-run (it couldn't be committed).
3. **Switch (under a lock, once):** flush pending scans, run `wol_command`, wait for the desktop's
   SSH port (skipped when it already answers), swap in the desktop environment.
4. **Desktop phase (SSH):** Hermes' `SSHEnvironment` with `sync_files=False`, `persistent=False`,
   `-o ServerAliveInterval=5 -o ServerAliveCountMax=2`, and every SSH command prefixed with
   `inhibit-exec --` so logind holds an `idle` block inhibitor for the entire process tree (`nohup`
   jobs included). Before each command (under a lock) a cheap `true` runs over SSH; on exit 255 or
   timeout, stale ControlMaster sockets are unlinked and, if the SSH port is closed, WoL runs. The
   command itself runs once and is never re-run.
   - **Pi→desktop barrier:** before the first desktop command, after any reconnect and after a failed barrier, wait until
     `GET /rest/db/completion?folder=…&device=<desktop_device_id>` reports `completion == 100` and
     nothing needed. `desktop_device_id` is checked first: it must not be the Pi Syncthing's own
     ID (`/rest/system/status` `myID`, whose completion is always 100) and must be in the folder's
     device list (`/rest/config/folders/<id>`); otherwise the command fails at once. On `sync_wait_timeout` the command fails with an error and does not run on a
     stale desktop.

## Caveats

- **Commit is per path, not per command.** An I/O error mid-commit leaves some of the command's
  paths new and the rest old (each one whole); the paths it touched are still scanned and the error
  is raised to the agent. Concurrent Pi commands each have their own overlay and their commits are
  serialized, but a commit still changes the lower dir under other running overlays (overlayfs
  behaviour for those is unspecified), and a later commit overwrites an earlier one per path.
- **Paths under `/mnt`.** Tools that resolve real paths (`pwd -P`, `realpath`, `readlink -f`,
  compiler messages) print `/mnt/sleepwalk/code/...` on the Pi. The session cwd is mapped back to
  `desktop_path`, but such paths can still end up in output or files; give the desktop the reverse
  symlink `/mnt/sleepwalk/code -> ~/code` so they work there too.
- **Special files** (fifos, sockets, devices) are not committed; Syncthing doesn't sync them either.
  Hard links are committed as separate files. File ownership is not preserved.
- **Mirror `noexec`:** with `mirror_dir` on a `noexec` mount, executing files from the tree fails
  with 126 and moves the command to the desktop (it would be the wrong architecture anyway).
- **Freshness assumption:** the mirror is treated as current when the Pi's Syncthing needs nothing.
  That holds because the desktop only suspends after an idle timeout, long enough to announce its
  changes; edits the desktop never announced are invisible to the Pi.
- **Missing-program detection is bash-side only.** Programs that an allowed program runs itself
  and whose failure it reports as an ordinary error are not detected: git hooks needing
  python/node, `git push` over ssh (no `ssh` on `PATH`), git's editor (`git commit` without `-m`),
  and `#!/usr/bin/env X` scripts whose 127 is masked (`./x.js || true`). These end with their
  normal error on the Pi and don't switch.
- **The allowlist is accident-proofing, not a sandbox.** Absolute paths (`/usr/bin/python3`,
  `env PATH=/usr/bin …`) run anything in the container, and the command is (userns-)root in its
  own mount namespace, so it could also unmount or remount the read-only mirror.
- **Hermes write guards** (`_stale_overwrite_blocker`) stat the Pi, where `desktop_path` is just an
  empty mount point, so they are a no-op for this backend.

## Setup & config

- **Container privileges (Pi):** root with `CAP_SYS_ADMIN` and an AppArmor profile that allows
  only the three mounts the plugin makes: an overlay (`fstype=overlay`, source `overlay`) onto
  `overlay_mount` under `/mnt` (e.g. `/mnt/sleepwalk/code`), a bind of `mirror_dir` onto itself,
  and that bind's read-only remount. No other filesystem types, no other bind sources or targets,
  no unmounting (the mounts go away with the command's namespace) and no propagation changes. The
  Home Assistant app's `sleepwalk` branch
  ([hermes-ha-addon](https://github.com/pepijndevos/hermes-ha-addon/tree/sleepwalk),
  `hermes_agent/apparmor.txt`) ships such a profile, docker-default plus
  `mount fstype=overlay overlay -> /mnt/sleepwalk/**` and bind/ro-remount rules for
  `/media/datadisk/**`. Adjust those paths there if yours differ. `mirror_dir` and `work_dir` may
  live under `/media`, e.g. a data disk added through Home Assistant's own *Local disk* storage
  (`/media/datadisk/code`, `/media/datadisk/.sleepwalk`). The mounts holding `overlay_mount`'s
  parent and `mirror_dir` must not be shared, or the overlays would leak out of the namespace; the
  plugin checks this at start. The container's root filesystem is private, and the Supervisor
  maps `/media` as `rslave`, which is fine. Non-root also works where unprivileged user namespaces
  are allowed (then `--map-root-user` and the `userxattr` overlay option are used; that's how the
  tests run).
- **Pi binaries:** util-linux `unshare` (busybox lacks `--kill-child`) and `mount`; `ripgrep`
  system-wide (only binaries in system directories are exposed, so without `rg` every first search
  wakes the desktop).
- **`work_dir`** (Pi work root for upper/work dirs and per-session temp files) must not be on
  overlayfs — a container's root filesystem usually is. Use e.g. a directory on the data disk
  outside the Syncthing folder (`/media/datadisk/.sleepwalk`).
- **`pi_home`** (default `dirname(desktop_path)`, e.g. `/home/pepijn`, so `~/code/...` paths stay
  right) is `HOME` for Pi commands and is created if missing; it must not be inside the synced
  tree (checked at start). Pi credentials live there and never in the mirror: `git config
  --global` (`~/.gitconfig`), `gh auth` (`~/.config/gh`), `~/.git-credentials`. A container-local
  dir is lost on container restart: to keep them, point `pi_home` at persistent storage (e.g.
  under `/data` or `/config` in the Home Assistant app).
- **Syncthing:** `mirror_dir` is a send-receive folder shared with the desktop. Keep permission
  syncing on (`ignorePerms: false`) or scripts lose their exec bit and cause 126 switches.
- **Desktop:** put `inhibit-exec` on `PATH` (requires `uv`; depends on `jeepney`), or set
  `inhibit_exec` to its full path.
- Configure via `plugins.entries.sleepwalk.settings` (see `sleepwalk/plugin.yaml`) or `SLEEPWALK_*`
  env vars (env takes precedence; `plugin.yaml` also supplies the defaults): `mirror_dir`, `desktop_path`, `overlay_mount`, `work_dir`, `ssh_host` (`host` or
  `user@host`; resolvable for TCP probes), `pi_home`, `ssh_user`, `ssh_port` (22), `ssh_key`, `wol_command`,
  `ssh_wait_timeout` (90), `inhibit_exec` (`inhibit-exec`), `allowlist`, `syncthing_url`,
  `syncthing_api_key`, `syncthing_folder`, `desktop_device_id`, `sync_wait_timeout` (120).
- Default allowlist (see `DEFAULT_ALLOWLIST`): shell and process basics, coreutils/text tools, `rg`,
  `fd`, `tree`, `file`, `diff`/`patch`, `git`, `gh`, `jq`/`yq`/`tomlq`, `sqlite3`, checksums and
  `tar`/`gzip`/`xz`/`zip`. `git`/`gh` use the Pi's own credentials from `pi_home`. An entry `name=alt` exposes `name`,
  pointing at the binary `alt` when `name` itself isn't installed: the default `fd=fdfind` makes
  Debian's `fdfind` available as `fd`. Names may only use `A-Za-z0-9._+[-` (not `.`/`..`);
  an invalid entry fails environment creation with a clear error.

## Tests

`tests/` uses real overlayfs (`unshare -r`), real processes and sshd, and a real pair of throwaway
Syncthing instances on loopback (watchers and periodic rescans off, so only the plugin's explicit
scans propagate commits) for the barrier tests. Other tests use a tiny real HTTP endpoint answering
"fresh/complete" and recording scanned paths, since they need the mirror and desktop to differ.

```
<hermes venv>/bin/python -m unittest discover -s tests -v
```

## Hermes internals used

- Public plugin API: `agent.terminal_env_provider.TerminalEnvironmentProvider`,
  `tools.environments.base.BaseEnvironment`.
- Non-public / protected Hermes internals:
  - `ProcessRegistry.spawn_via_env` command shape (`nohup ... hermes_bg_`) to detect
    `background=true` — **most fragile** (a format change silently breaks immediate switching).
  - `SSHEnvironment._build_ssh_command` (inject `ServerAlive*` options and `inhibit-exec --`)
  - `SSHEnvironment._run_ssh` (pre-command `true` health check)
  - `BaseEnvironment._before_execute` (hook for that check and the sync barrier)
  - `SSHEnvironment._control_sockets` (unlink stale ControlMaster sockets when the check fails)
  - `tools.environments.base_output._popen_bash` (spawn `unshare` with Hermes' async stdin piping)
  - `BaseEnvironment._wait_for_process` (decide switch/commit and clean up overlay dirs; marked
    "not overridden" in Hermes; an exception raised there must propagate out of `execute()`), `BaseEnvironment._cwd_marker` (tell the wrapper's failed `cd`
    apart from a command's exit 126), the `execute()` `yield_handler` kwarg (dropped in Pi phase)
  - `BaseEnvironment._parse_cwd_marker` (map `pwd -P` cwds under `overlay_mount` back to
    `desktop_path`)
  - `BaseEnvironment._run_bash` and `get_temp_dir` (documented subclass hooks)
  - `tools.environments.ssh.SSHEnvironment` (subclassed for desktop execution)
  - `tools.environments.base.EnvironmentConnectionError` (wake, barrier and commit failures)
