# hermes-sleepwalk

**Let your PC sleep. Keep its power.**

[Hermes](https://github.com/NousResearch/hermes-agent) is most useful when it's always
reachable — from Telegram, from your phone, at 3 a.m. But leaving a big desktop on all day just so
an agent *might* need it wastes power and makes noise. Moving the agent to a Raspberry Pi keeps it
reachable, but then it can't build your code, run your tests or touch your GPU.

sleepwalk is a Hermes terminal backend that gives you both:

- **Hermes lives on a small always-on box** (a Pi, a NAS, a Home Assistant machine).
- **Light work stays there.** Reading code, searching, editing files, `git` and `gh` run on the
  Pi, against a [Syncthing](https://syncthing.net) copy of your desktop's workspace. Your
  desktop keeps sleeping.
- **Heavy work wakes the desktop.** The moment a command needs something the Pi doesn't have
  (`cargo`, `pytest`, `make`, a GPU…), sleepwalk sends a Wake-on-LAN packet, waits for SSH,
  makes sure the desktop has every change the Pi made, and runs the command there.
- **The desktop stays awake while it works, and only then.** Every remote command holds a
  logind idle inhibitor, so the desktop won't suspend in the middle of a build, and goes back to
  sleep on its normal idle timer once Hermes is done.

From the agent's point of view it's one ordinary terminal. It doesn't need to know where its
commands run.

## How a session flows

1. A new conversation starts. If the desktop answers on SSH, the session goes straight to the
   desktop. Otherwise it starts on the Pi.
2. On the Pi, each command runs in a private overlay over the synced workspace. When it
   finishes, its file changes are written back into the Syncthing folder and synced to the
   desktop the next time it's awake.
3. The first command the Pi can't run (exit 127, "command not found") throws away its own
   changes, wakes the desktop and runs again there.
4. If the desktop later suspends mid-session, the next command finds it asleep and hands the
   session back to the Pi instead of waking it — but only for work the Pi can do. A command the
   Pi can't run, a background job, work whose directory is outside the synced workspace, or a
   mirror that is not up to date still wakes the desktop. Falling back does not wake the PC a
   second time: the wake that carried you to the desktop is paid once.

A session left idle for longer than Hermes' terminal lifetime (five minutes by default) is rebuilt
on its next command, so the phase is re-decided from scratch after any idle gap.

The Pi only gets a small allowlist of programs (shell basics, coreutils, `rg`, `git`, `gh`,
`jq`, …), so nothing accidentally builds aarch64 artefacts into your tree.

## Setup

You need:

- **A desktop** (Linux with systemd-logind) that suspends when idle, can be woken over the
  network, and runs an SSH server.
- **An always-on Linux box** running Hermes (≥ 0.23), with root plus `CAP_SYS_ADMIN` or
  unprivileged user namespaces, and util-linux `unshare`/`mount` (busybox's lack
  `--kill-child`).
- **Syncthing** on both, sharing the workspace you want Hermes to work in (e.g. `~/code`).

The examples below use `~/code` on a desktop called `desktop` (user `me`), and a Pi that keeps
the synced copy at `/srv/code`. Replace these with your own paths and names.

### 1. Desktop: SSH, Wake-on-LAN, inhibit-exec

- **SSH.** Make a key for Hermes on the Pi and add the public half to `~/.ssh/authorized_keys`
  on the desktop. Check that `ssh -i <key> me@desktop true` works from the Pi without a prompt.
  Use an address the Pi can resolve: sleepwalk probes the SSH port to tell whether the desktop
  is awake.
- **Wake-on-LAN.** Turn it on in the BIOS/UEFI and on the network card
  (`ethtool -s <iface> wol g`, or the "Wake on LAN" setting in NetworkManager). Then suspend
  the desktop and check that `wakeonlan <MAC>` on the Pi wakes it. Any command that wakes the
  desktop will do (e.g. a call to Home Assistant's `wake_on_lan.send_magic_packet`).
- **Suspend on idle.** Use your desktop environment's normal power settings. sleepwalk doesn't
  suspend anything itself, it only holds the desktop awake while a command is running.
- **inhibit-exec.** Copy [`inhibit-exec`](inhibit-exec) somewhere on the desktop's `PATH`
  (e.g. `~/.local/bin/`). It is a `uv run --script` file, so the desktop needs
  [uv](https://docs.astral.sh/uv/). `inhibit-exec -- sleep 60 & systemd-inhibit --list` should
  list an `idle` block.
- **Reverse path (optional).** Tools on the Pi sometimes print real paths such as
  `/mnt/sleepwalk/code/...`. `sudo mkdir -p /mnt/sleepwalk && sudo ln -s ~/code
  /mnt/sleepwalk/code` makes those paths work on the desktop too.

### 2. Syncthing

- Share the workspace folder between the desktop and the Pi, **Send & Receive on both sides**.
  A Receive Only folder on the Pi silently drops everything Hermes does there, and the desktop
  then waits forever for changes that never arrive.
- Leave permission syncing on (`ignorePerms: false`). Otherwise scripts lose their exec bit.
- Write down three things: the **folder ID**, the **desktop's device ID** (Actions → Show ID on
  the desktop) and the **Pi Syncthing's API key** (Actions → Settings → General on the Pi).
- The Pi's REST API must be reachable from Hermes (default `http://127.0.0.1:8384`).
- Desktop suspends are safe because the desktop only suspends after its idle timeout, which
  gives Syncthing time to send its last changes. Don't suspend it straight after saving.

### 3. Hermes on the always-on box

Install the plugin by putting its `sleepwalk/` directory in Hermes' plugin directory and enabling
it:

```sh
git clone https://github.com/pepijndevos/hermes-sleepwalk ~/hermes-sleepwalk
ln -s ~/hermes-sleepwalk/sleepwalk ~/.hermes/plugins/sleepwalk
hermes plugins enable sleepwalk
```

Make it the terminal backend and configure it in `~/.hermes/config.yaml`:

```yaml
terminal:
  backend: sleepwalk

plugins:
  entries:
    sleepwalk:
      settings:
        desktop_path: /home/me/code           # the workspace on the desktop
        mirror_dir: /srv/code                 # Syncthing's copy of it on the Pi
        overlay_mount: /mnt/sleepwalk/code    # scratch mount point, must be under /mnt
        work_dir: /srv/.sleepwalk             # overlay scratch space: not on overlayfs, not synced
        pi_home: /srv/pi-home                 # HOME for Pi commands: persistent, not synced
        ssh_host: desktop
        ssh_user: me
        ssh_key: /srv/pi-home/.ssh/desktop_key
        wol_command: wakeonlan AA:BB:CC:DD:EE:FF
        inhibit_exec: /home/me/.local/bin/inhibit-exec
        syncthing_url: http://127.0.0.1:8384
        syncthing_folder: <folder ID>
        desktop_device_id: <desktop device ID>
```

Put the API key in `~/.hermes/.env` instead of the config:

```sh
SLEEPWALK_SYNCTHING_API_KEY=...
```

Every setting can also be given as a `SLEEPWALK_<NAME>` environment variable, and those win over
`config.yaml`. Settings are read when a session starts, so a change applies from the next
conversation on.

**Credentials for the Pi.** Pi commands get a clean environment (`PATH`, `HOME`, `TMPDIR`,
`LANG`) with `HOME=pi_home`. Hermes' own environment variables such as `GH_TOKEN` don't reach
them. Log in once with that home:

```sh
HOME=/srv/pi-home gh auth login && HOME=/srv/pi-home gh auth setup-git
HOME=/srv/pi-home git config --global user.name "Your Name"
HOME=/srv/pi-home git config --global user.email you@example.com
```

`ssh` isn't on the Pi's allowlist (a command that wakes things up should run on the desktop).
To push to ssh remotes from the Pi, give only git an explicit ssh command:

```sh
HOME=/srv/pi-home git config --global core.sshCommand \
  "/usr/bin/ssh -i /srv/pi-home/.ssh/id_ed25519 -o IdentitiesOnly=yes \
   -o UserKnownHostsFile=/srv/pi-home/.ssh/known_hosts -o StrictHostKeyChecking=accept-new"
```

If `pi_home` is left empty it defaults to `dirname(desktop_path)` (e.g. `/home/me`), so `~/code`
works as-is. With your own `pi_home`, add `ln -s <desktop_path> <pi_home>/code`.

**Install `ripgrep`** on the Pi, or every first search wakes the desktop.

**Check it.** Let the desktop sleep, start a new conversation and ask Hermes to run
`uname -m`: it should say `aarch64` (the Pi). Then ask for something the Pi doesn't have, such
as `cargo --version`. The desktop should wake up, and `uname -m` now says `x86_64`.

### Running Hermes in a container (Home Assistant)

The Pi side mounts an overlay per command. In a container that needs root, `CAP_SYS_ADMIN` and
an AppArmor profile that allows exactly those mounts: an overlay onto `overlay_mount` under
`/mnt`, a bind of `mirror_dir` onto itself and that bind's read-only remount. Nothing else. The
`sleepwalk` branch of the Home Assistant app
[hermes-ha-addon](https://github.com/pepijndevos/hermes-ha-addon/tree/sleepwalk) ships such a
profile (`hermes_agent/apparmor.txt`). It expects `overlay_mount` under `/mnt/sleepwalk/` and
`mirror_dir` under `/media/datadisk/`, e.g. a data disk added through Home Assistant's *Local
disk* storage (`/media/datadisk/code`, `/media/datadisk/.sleepwalk`). Adjust the paths there if
yours differ. Use `pi_home: /config` there, so `gh`/`git` logins made in the app's terminal are
the ones Pi commands use.

The mounts that hold `overlay_mount`'s parent and `mirror_dir` must not be shared, or overlays
would leak out of the command's namespace. sleepwalk checks this at start. A container's root
filesystem is private, and the Supervisor maps `/media` as `rslave`, which is fine. Without root,
unprivileged user namespaces work too (that's how the tests run).

---

The rest of this README is the detailed design, for the curious and for contributors.

## How it works (in detail)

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
  changes; edits the desktop never announced are invisible to the Pi. Handing a session back to the
  Pi mid-session rests on the same assumption: the desktop phase's last announce has to have landed
  before it slept, or the Pi works from a mirror that is briefly behind.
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

## Configuration reference

All keys (see `sleepwalk/plugin.yaml` for descriptions and defaults): `mirror_dir`,
`desktop_path`, `overlay_mount`, `work_dir`, `pi_home`, `ssh_host` (`host` or `user@host`),
`ssh_user`, `ssh_port` (22), `ssh_key`, `wol_command`, `ssh_wait_timeout` (90), `inhibit_exec`
(`inhibit-exec`), `allowlist`, `syncthing_url`, `syncthing_api_key`, `syncthing_folder`,
`desktop_device_id`, `sync_wait_timeout` (120).

**Allowlist.** The default (`DEFAULT_ALLOWLIST`) is shell and process basics,
coreutils/text tools, `rg`, `fd`, `tree`, `file`, `diff`/`patch`, `git`, `gh`,
`jq`/`yq`/`tomlq`, `sqlite3`, checksums and `tar`/`gzip`/`xz`/`zip`. Only binaries from system
directories are used. An entry `name=alt` exposes `name` and points it at the binary `alt` when
`name` itself isn't installed: the default `fd=fdfind` makes Debian's `fdfind` available as
`fd`. Names may only use `A-Za-z0-9._+[-` (not `.`/`..`), and an invalid entry fails
environment creation with a clear error.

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
  - `SSHEnvironment.__init__(probe_only=…)` — what gives a detachable desktop its own ControlPath,
    so a stale `cleanup()` (explicit or from `__del__`) can never close a successor's master
  - `tools.environments.base_output._popen_bash` (spawn `unshare` with Hermes' async stdin piping)
  - `BaseEnvironment._wait_for_process` (decide switch/commit and clean up overlay dirs; marked
    "not overridden" in Hermes; an exception raised there must propagate out of `execute()`), `BaseEnvironment._cwd_marker` (tell the wrapper's failed `cd`
    apart from a command's exit 126), the `execute()` `yield_handler` kwarg (dropped in Pi phase)
  - `BaseEnvironment._parse_cwd_marker` (map `pwd -P` cwds under `overlay_mount` back to
    `desktop_path`)
  - `BaseEnvironment._run_bash` and `get_temp_dir` (documented subclass hooks)
  - `tools.environments.ssh.SSHEnvironment` (subclassed for desktop execution)
  - `tools.environments.base.EnvironmentConnectionError` (wake, barrier and commit failures)
