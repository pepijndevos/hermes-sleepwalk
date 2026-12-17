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

## How a command flows

Every command picks its machine on its own; a conversation has no "mode".

1. If the desktop answers on SSH, the command runs there.
2. Otherwise it runs on the Pi, in a private overlay over the synced workspace. When it
   finishes, its file changes are written back into the Syncthing folder and synced to the
   desktop the next time it's awake.
3. A command the Pi can't run — a denied tool (`gcc`, `make`, `cargo`, …), a missing command
   (exit 127), exit 126, or an OOM kill — throws away its own changes, wakes the desktop and runs
   again there. Background jobs and a Pi copy that is not up to date wake the desktop straight
   away.

So a conversation follows the desktop: once the desktop suspends, the next command runs on the Pi
without waking it, and once something wakes the desktop, commands run there again.

The Pi refuses the toolchain that would build on it (`gcc*`, `make`, `cargo`, …) with stubs:
running one, or letting another program run it, wakes the desktop instead of putting aarch64
artefacts into your tree.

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
`LANG`) with `HOME=pi_home`. `TMPDIR` is `/tmp`, the same path as on the desktop: Hermes stages
files under the environment's temp dir and may run the next command on either side. Hermes' own environment variables such as `GH_TOKEN` don't reach
them. Log in once with that home:

```sh
HOME=/srv/pi-home gh auth login && HOME=/srv/pi-home gh auth setup-git
HOME=/srv/pi-home git config --global user.name "Your Name"
HOME=/srv/pi-home git config --global user.email you@example.com
```

Stubs only deny the names listed under `stubs`; everything else on the Pi's `PATH` runs there.
To push to ssh remotes from the Pi, give git an explicit ssh command:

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

The Pi side mounts an overlay per command directly onto `desktop_path`. In a container that needs
root, `CAP_SYS_ADMIN` and an AppArmor profile that allows exactly those mounts: an overlay onto
`desktop_path`, a bind of `/config/home` onto `/home/<user>`, a bind of `mirror_dir` onto itself
and that bind's read-only remount, and a read-write remount of `/sys/fs/cgroup`. Nothing else.
The `sleepwalk` branch of the Home Assistant app
[hermes-ha-addon](https://github.com/pepijndevos/hermes-ha-addon/tree/sleepwalk) ships such a
profile (`hermes_agent/apparmor.txt`), bind-mounts the persistent home onto `desktop_path`'s
parent, and prepares the memory cgroup Pi commands run in (`cgroup`/`memory_max`, see the
configuration reference). Set the add-on's `user_home` option — its `/config/home` is bind-mounted
onto `/home/<user>` there — and omit `pi_home`, so it defaults to `dirname(desktop_path)`: the
`gh`/`git` logins made in the app's terminal are then the ones Pi commands use. Adjust the paths if yours differ.

The mounts that hold `desktop_path`'s parent and `mirror_dir` must not be shared, or overlays
would leak out of the command's namespace. sleepwalk checks this at start. A container's root
filesystem is private, and the Supervisor maps `/media` as `rslave`, which is fine. Without root,
unprivileged user namespaces work too (that's how the tests run).

---

The rest of this README is the detailed design, for the curious and for contributors.

## How it works (in detail)

One environment class serves every session; `uses_host_filesystem = False`, so Hermes' file tools
go through `execute()` too. At start the plugin checks `desktop_path` is a real directory — a
leftover symlink from the old `/mnt` layout is refused — and mounts the per-command overlay
directly onto it. The design rationale is in [docs/stateless-routing.md](docs/stateless-routing.md).

1. **Routing, per command:** a quick TCP connect to the desktop's SSH port. If it answers, the
   command runs on the desktop (4.), so the Pi never edits the mirror under a live desktop.
   Otherwise it runs on the Pi (2.), and moves to the desktop only when the Pi cannot take it.
2. **On the Pi:**
   - **Stale check:** `GET /rest/db/status?folder=…`; if `needTotalItems > 0` the mirror is behind
     the desktop → wake it and run there (no local run). Syncthing unreachable or erroring (here
     or in the scan before it) fails the command without waking anything.
   - **Run:** `unshare --mount --propagation unchanged --pid --fork --kill-child` (as root; the
     container's AppArmor profile refuses `private`, which changes the propagation of `/`, so the
     plugin instead refuses to start if the mounts holding `desktop_path` or
     `mirror_dir` are shared;
     unprivileged runs use `--map-root-user --propagation private`) mounts a plain
     overlayfs (lower = `mirror_dir`, fresh upper/work dirs under the Pi work root,
     `redirect_dir=off,metacopy=off`) directly at `desktop_path`, then bind-remounts `mirror_dir`
     read-only inside the namespace: direct writes to the mirror fail with `EROFS` (no wake; only
     the commit, outside the namespace, writes to it). The mount is private to the command, so
     neither the rest of the container nor Syncthing sees it; the pid namespace kills stray
     background jobs when the command exits. `PATH` puts a stub dir first: every denied name
     (`stubs`) exits 127 and records the miss, even when another program execs it through `PATH`
     (so e.g. `make`/`gcc` never put aarch64 artefacts into the tree). `HOME` is
     `pi_home`, a container-local dir outside the synced tree. Writes outside `desktop_path` and
     `mirror_dir` (including `HOME`) simply happen in the container and are never rolled back.
     The command also runs in its own memory cgroup under `cgroup` with `memory.max = memory_max`
     and no swap; an OOM kill recorded there trips the wake too.
   - **Needs the desktop** — the not-found flag (a stubbed or missing name;
     `command_not_found_handle`, a missing-command `command -v`/`type`/`hash`/`which`, which also
     catches masked misses like `foo || true`, `env`/`timeout`/`xargs` exiting 127, and
     `find -exec`/`-execdir`/`-ok`/`-okdir` naming a program that isn't on `PATH`); exit 126 (not
     executable, wrong architecture, the wrapper's own failed `cd`) or 127; an OOM kill recorded in
     the command's memory cgroup — the upper dir is discarded, the desktop is woken (3.) and the
     command runs once there.
   - **Otherwise** (any other exit code, failing tests included) the upper dir is **committed**
     into `mirror_dir` under a commit lock (one commit at a time): whiteouts delete the lower
     path, opaque dirs replace the lower dir wholesale, files/symlinks/dirs are copied with mode and
     mtime. New content is built under a `.syncthing.*.tmp` name next to the target (Syncthing
     ignores those) and renamed over it, so each path is either old or new, never missing or
     truncated; dir modes are set after their children (read-only dirs). Then Syncthing is told exactly
     what changed: `POST /rest/db/scan?folder=…&sub=…` for each top-most changed path (no full
     rescan, no reliance on its watcher). A failed scan is reported in the output and retried
     before the next Pi command and before the next desktop barrier.
   - Interrupted, timed-out or signal-killed (negative exit code, e.g. Hermes' hard timeout) Pi
     commands are rolled back (upper discarded) and wake nothing; the output gets a note that the
     command's file changes were discarded.
   - **Desktop used meanwhile:** a process-wide counter of desktop commands (any session) is
     read when a Pi command starts. If it moved by commit time, a desktop command is still
     running, or the desktop's SSH port answers then, the command is not committed: its changes
     are discarded with a note to rerun it. A desktop command bumps the counter under the commit
     lock, so it waits for an in-flight commit and its barrier scans that commit's paths.
   - Hermes `background=true` commands wake the desktop immediately; a Pi command is never handed
     to the background mid-run (it couldn't be committed). The process registry's polls and kills
     of a background job (they name `/tmp/hermes_bg_*`, or `kill -- -<pid>`) never run on the Pi
     and never wake: with the desktop asleep they return a "not run" result that Hermes'
     `not_run()` hook skips instead of reporting the job exited.
   - The wake is logged with the signal that tripped it: `command needs the desktop: command not
     found`, `exit 126`, `exit 127` or `OOM kill at memory_max …`.
3. **Wake (one at a time):** run `wol_command` and wait for the desktop's SSH port (skipped when
   it already answers). Every WoL is logged at INFO (`sleepwalk: waking the desktop for task
   <id>: <reason>`), so an unexpected wake can be traced to its session.
4. **On the desktop (SSH):** Hermes' `SSHEnvironment` (built on a session's first desktop
   command, then reused) with `sync_files=False`, `persistent=False`,
   `-o ServerAliveInterval=5 -o ServerAliveCountMax=2`, every SSH command prefixed with
   `inhibit-exec --` so logind holds an `idle` block inhibitor for the entire process tree (`nohup`
   jobs included), and `SSH_CONNECTION`/`SSH_CLIENT`/`SSH_TTY` cleared for every command (`env -u`
   in front of the remote command — the snapshot bootstrap rides the same command, keeping them
   out of the snapshot — so CLIs like `agy` don't switch to remote behaviour. Before each command
   a probe reads the desktop's *token* over SSH (`boot_id` plus the suspend counter
   `/sys/power/suspend_stats/success`, so it changes on every reboot and resume; output other than
   exactly those two lines counts as a token never seen, so the barrier runs). On exit 255 or
   timeout, stale ControlMaster sockets are unlinked; if the SSH port is closed by then the desktop
   fell asleep and the command runs on the Pi instead (no wake), otherwise the probe is retried
   once over a fresh connection. The command itself runs once and is never re-run.
   - **Pi→desktop barrier, when due:** it costs seconds on a Pi, so it runs only when the
     `(token, Pi commits)` pair differs from the one the last successful barrier saw — that is,
     after the desktop resumed or rebooted, or after a Pi command committed changes (any
     session). There is no desktop→Pi barrier: each desktop command holds an idle inhibitor, and
     once it is released the desktop stays up a full idle timeout, long after Syncthing's watcher
     has sent its changes. The barrier flushes pending scans, then waits until
     `GET /rest/db/completion?folder=…&device=<desktop_device_id>` reports `completion == 100` and
     nothing needed. `desktop_device_id` is checked first: it must not be the Pi Syncthing's own
     ID (`/rest/system/status` `myID`, whose completion is always 100) and must be in the folder's
     device list (`/rest/config/folders/<id>`); otherwise the command fails at once. On `sync_wait_timeout` the command fails with an error and does not run on a
     stale desktop.
5. **Notes to the agent:** terminal-tool commands (`bounded_capture`) get a one-line note before
   the first command of a session and whenever a command runs on a different machine than the
   session's previous one: `[PC asleep: running on the Pi; exit 126/127/137 wakes it]` (no `137`
   with `memory_max: 0`), `[PC awake: running on the PC]`, or `[PC woken for this command]` when
   this command sent the WoL. A note earned by a file-tool call waits for the next terminal
   command (a wake it caused reads `[PC woken (by an earlier call)]`); file tools parse a clean
   output.
6. **cwd:** one session cwd. A command in it (or with no cwd) hands it to the desktop and takes the
   desktop's cwd back; a one-off cwd (a background poll's `/`) runs there and changes neither.

## Caveats

- **Commit is per path, not per command.** An I/O error mid-commit leaves some of the command's
  paths new and the rest old (each one whole); the paths it touched are still scanned and the error
  is raised to the agent. Concurrent Pi commands each have their own overlay and their commits are
  serialized, but a commit still changes the lower dir under other running overlays (overlayfs
  behaviour for those is unspecified), and a later commit overwrites an earlier one per path.
- **Special files** (fifos, sockets, devices) are not committed; Syncthing doesn't sync them either.
  Hard links are committed as separate files. File ownership is not preserved.
- **Mirror `noexec`:** with `mirror_dir` on a `noexec` mount, executing files from the tree fails
  with 126 and moves the command to the desktop (it would be the wrong architecture anyway).
- **Freshness assumption:** the mirror is treated as current when the Pi's Syncthing needs nothing.
  That holds because the desktop only suspends after an idle timeout, long enough to announce its
  changes; edits the desktop never announced are invisible to the Pi. Running on the Pi right after
  the desktop slept rests on the same assumption: a manual suspend straight after a desktop
  command, or a Syncthing outage for the whole idle timeout, leaves the Pi briefly behind.
- **Paths outside `desktop_path` are per machine.** After a desktop command `cd /tmp`, the next
  command runs in `/tmp` on whichever machine it lands on. A directory that exists only on the
  desktop makes the Pi's `cd` fail (exit 126), which wakes the desktop.
- **Missing-program detection covers the denied names and bash-visible misses.** A stubbed name is
  caught even when another program execs it through `PATH` (pip calling gcc, make calling cc). Not
  caught: git hooks (they run under `sh`, without the bash hooks) whose tools are missing on the
  Pi, git's editor (`git commit` without `-m`), and `#!/usr/bin/env X` scripts whose 127 is masked
  (`./x.js || true`) when X isn't stubbed. These end with their normal error on the Pi and don't
  wake the desktop.
- **The stubs are accident-proofing, not a sandbox.** Absolute paths (`/usr/bin/python3`,
  `env PATH=/usr/bin …`) run anything in the container, and the command is (userns-)root in its
  own mount namespace, so it could also unmount or remount the read-only mirror. Pi commands run
  as root, so the memory cgroup is accident-proofing in the same way: its files are writable and a
  command could raise its own `memory.max` or edit the container's other cgroup files. Stubbed
  names still answer probes: `command -v gcc` finds the stub and exits 0 — only running one wakes
  the desktop.
- **Hermes write guards** (`_stale_overwrite_blocker`) stat the Pi, where `desktop_path` is an
  empty mount point between commands, so they are a no-op for this backend.

## Configuration reference

All keys (see `sleepwalk/plugin.yaml` for descriptions and defaults): `mirror_dir`,
`desktop_path`, `work_dir`, `pi_home`, `ssh_host` (`host` or `user@host`), `ssh_user`,
`ssh_port` (22), `ssh_key`, `wol_command`, `ssh_wait_timeout` (90), `inhibit_exec`
(`inhibit-exec`), `stubs`, `cgroup` (`/sys/fs/cgroup/sleepwalk`), `memory_max` (`500M`),
`syncthing_url`, `syncthing_api_key`, `syncthing_folder`, `desktop_device_id`,
`sync_wait_timeout` (120).

**Stubs.** Space/comma-separated fnmatch patterns of command names denied on the Pi; the default
denies the toolchain that would build aarch64 artefacts into your tree: `gcc*`, `g++*`,
`c89-gcc`, `c99-gcc`, `cc`, `c++`, `cpp*`, `*-linux-gnu-*`, `as`, `ld`, `ld.bfd`, `ld.gold`,
`make`, `gmake`, `cmake`, `ninja`, `cargo`, `rustc`, `go`. Glob patterns are expanded against the
names the Pi's `PATH` actually holds; literal names are stubbed even when absent — cheap and
future-proof. Each stub exits 127 and records the miss, so even a subprocess that execs a denied
name through `PATH` trips the wake. (`ld*` is deliberately not a pattern — the loader `ldd`/`ld.so`
keeps working.) An invalid pattern fails environment creation with a clear error.

**Memory limit.** Every Pi command runs in its own cgroup under `cgroup` with `memory.max =
memory_max` and no swap; an OOM kill recorded there trips the wake. `memory_max: 0` disables the
limit. If `memory_max` is set but the cgroup is missing, not writable, or does not enable the
memory controller for its children (`cgroup.subtree_control`), environment creation fails with a
clear error — the HA add-on prepares it; outside HA, set it up yourself or set `memory_max: 0`.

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
    `background=true` — **most fragile** (a format change silently breaks waking for background jobs).
    Likewise the registry's poll (`log_delta_command`, naming `hermes_bg_*` files) and kill
    (`kill -- -<pid>`) shapes, and the `not_run()` hook `process_registry_env_log.unreachable_tick`
    calls to skip a poll that never reached the job.
  - `SSHEnvironment._build_ssh_command` (inject `ServerAlive*` options, `env -u` for the SSH
    session vars and `inhibit-exec --`)
  - `SSHEnvironment._run_ssh` (pre-command token probe)
  - `SSHEnvironment._control_sockets` (unlink stale ControlMaster sockets when the probe fails)
  - `tools.environments.base_output._popen_bash` (spawn `unshare` with Hermes' async stdin piping)
  - `BaseEnvironment._wait_for_process` (decide wake/commit and clean up overlay dirs; marked
    "not overridden" in Hermes; an exception raised there must propagate out of `execute()`), the
    `execute()` `yield_handler` kwarg (dropped on the Pi) and `bounded_capture` kwarg (the
    notes ride on terminal-tool commands only; file-op probes parse a clean output)
  - `BaseEnvironment._run_bash` and `get_temp_dir` (documented subclass hooks)
  - `pm.user_facing.user_facing_path` (Pi PATH ordered like the stock local terminal: system
    tools before Hermes' managed Python/Node copies)
  - `tools.environments.ssh.SSHEnvironment` (subclassed for desktop execution) and
    `BaseEnvironment.cwd` (one session cwd, handed to whichever machine runs the command)
  - `tools.environments.base.EnvironmentConnectionError` (wake, barrier and commit failures)
