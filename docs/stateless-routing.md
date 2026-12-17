# Stateless per-command routing

Status: implemented (2026-12-17). Supersedes the phase model of `reverse-transition.md`.

## Rule

Every command picks its machine on its own; a session has no phase.

1. **PC reachable** (`_ssh_up`): run it on the PC, after the Pi→PC barrier when one is due.
2. **Otherwise run it on the Pi** (overlay, commit, scan — unchanged). When the Pi cannot take it
   — the needs-the-desktop signals (not-found flag, exit 126/127, OOM kill; the wake is logged as
   `command needs the desktop: <signal>`), a background command (`_BG_RE`), or a Pi mirror that
   is behind (`needTotalItems > 0`) — discard the Pi run, wake the PC (logged), barrier, run it
   there once.
3. **Syncthing failing** (a scan or the status call) raises `EnvironmentConnectionError` and wakes
   nothing: an outage on the Pi is no reason to wake the PC.
4. **Background-job housekeeping** — the process registry's polls (they name `/tmp/hermes_bg_*`)
   and kills (`kill -- -<pid>`), `_BG_POKE_RE` — never run on the Pi and never wake: with the PC
   unreachable they return a not-run result that the environment's `not_run()` recognises, the
   hook Hermes' `unreachable_tick` uses to skip the poll rather than report an exit. Spawning a
   background job still wakes the PC.

A session that starts while the PC is awake is not special: `create_environment` always returns
the one environment class.

## Why no PC→Pi barrier

`inhibit-exec` holds a logind `idle` block for every PC command. PowerDevil 6.8.4 maps a logind
`idle` block to ChangeScreenSettings, which implies InterruptSession, so auto-suspend is skipped
while it is held; on every inhibition change it calls `KIdleTime::simulateUserActivity()` and
re-registers the action timers. After each PC command the PC therefore stays up a full
auto-suspend timeout (default 900 s on AC), while Syncthing's watcher pushes within
`fsWatcherDelayS` (10 s). Only a manual suspend or a Syncthing outage for the whole timeout
leaves the Pi stale. A full rescan of `~/code` measured 87–99 s, so a per-command barrier was
rejected.

## Pi→PC barrier: when it is due

`/rest/db/completion` for the desktop device costs ~2.9 s on the Pi, so it runs only when due.
Module-level state shared by every session in the Hermes process (the only writer of Pi commits):

- `_pi_commits`: incremented on every Pi command that committed changes (any session); a Pi
  command that changed nothing owes the PC nothing.
- `_unscanned`: committed mirror paths not yet announced to Syncthing; the barrier flushes them.
- PC token: what the PC's liveness probe (`_PROBE`) prints — `boot_id` plus
  `/sys/power/suspend_stats/success`; it changes on every reboot and every resume. Only exit 0
  with exactly two non-empty lines is a token; anything else from a live connection counts as a
  token never seen before, so the barrier runs (simpler than failing the command, and safe).
- `_confirmed`: the `(token, pi_commits)` pair the last successful barrier saw.

Before a PC command: probe; if `(token, _pi_commits) != _confirmed`, flush scans, run
`_wait_desktop_synced`, then record it. A probe that fails (exit 255 or timeout) unlinks the stale
ControlMaster sockets; with the port closed by then the PC fell asleep since `_ssh_up`: run on the
Pi instead (no wake). With the port open, retry once over a fresh connection, then fail.

## Concurrency guard

- `_pc_runs`: incremented before every PC command (any session). A Pi command stamps it at spawn
  and is not committed when it moved.
- `_pc_active`: PC commands running now (incremented with `_pc_runs`, decremented when the command
  ends). No Pi commit while it is non-zero: a Pi command spawned during a long PC command whose
  port closed meanwhile would otherwise pass both other checks.
- `_ssh_up` answering at commit time refuses the commit too.

A refused commit keeps the existing message (discarded, rerun). This replaces the per-session
`_gen`. The bump happens after the probe, under the commit lock, so it waits for a commit in flight
and the barrier that follows scans its paths. Wakes are serialised too (`_wake_lock`): two
commands that need the PC, from any sessions, send one WoL.

## Removed

`PiEnvironment._desktop` phase, `_gen`, `_switch`, `_detach_desktop`, `_DesktopAsleep`,
`fall_back`/standalone `DesktopEnvironment` sessions, `_can_return_cwd`, the per-env `_synced`.
The SSH side stays a lazily built, reused `SSHEnvironment` subclass with the existing keepalive,
`env -u` SSH vars and `inhibit-exec` prefix; a dead probe still unlinks stale ControlMaster
sockets.

## Notes to the agent

A note precedes the first terminal-tool command, and any command that runs on the other machine
than this session's previous one: `[PC asleep: running on the Pi; exit 126/127/137 wakes it]`,
`[PC awake: running on the PC]`, `[PC woken for this command]`. Only commands with
`bounded_capture` carry notes (file tools parse clean output); a note earned by a file-tool call
stays pending for the next terminal command, and a wake it caused reads
`[PC woken (by an earlier call)]`.

## cwd

One session cwd (`self.cwd`). A command that may move the session (no explicit cwd, the session
cwd, or `allow_cwd_fallback`, the base class's rule) hands it to the PC side and takes the PC's
cwd back afterwards. A one-off cwd (a background poll's `/`) runs there and changes neither.

## Unchanged

Overlay/commit/scan, stubs, memory cgroup, WoL logging, `/tmp` temp dir, cwd handling on the Pi
(a cwd missing on the Pi exits 126 and wakes; paths outside `desktop_path` are per machine).
