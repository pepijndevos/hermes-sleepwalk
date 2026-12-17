# Stateless per-command routing

Status: implemented (2026-12-17). Supersedes the phase model of `reverse-transition.md`.

## Rule

Every command picks its machine on its own; a session has no phase.

1. **PC reachable** (`_ssh_up`): run it on the PC, after the Pi→PC barrier when one is due.
2. **Otherwise run it on the Pi** (overlay, commit, scan). When the Pi cannot take it — the
   needs-the-desktop signals (not-found flag, exit 126/127, OOM kill; the wake is logged as
   `command needs the desktop: <signal>`) or a background command (`_BG_RE`) — discard the Pi
   run, wake the PC (logged), barrier, run it there once.

A session that starts while the PC is awake is not special: `create_environment` always returns
the one environment class.

## Trust, not checks, for PC→Pi freshness

The Pi runs on its mirror without asking Syncthing whether it is behind. `inhibit-exec` holds a
logind `idle` block for every PC command. PowerDevil 6.8.4 maps a logind `idle` block to
ChangeScreenSettings, which implies InterruptSession, so auto-suspend is skipped while it is held;
on every inhibition change it calls `KIdleTime::simulateUserActivity()` and re-registers the action
timers. After each PC command the PC therefore stays up a full auto-suspend timeout (default 900 s
on AC), while Syncthing's watcher pushes within `fsWatcherDelayS` (10 s). A full rescan of
`~/code` measured 87–99 s, so a per-command barrier was rejected.

Accepted exposures: a manual suspend right after an edit, and the Pi's Syncthing being down longer
than the idle timeout (e.g. an add-on restart while editing on the PC). The Pi then runs on stale
files until Syncthing catches up; a clash becomes a Syncthing conflict copy, not a loss.

Background-job polls (the process registry reads `/tmp/hermes_bg_*` every 2 s) are ordinary
commands. A job holds the PC awake, so they reach the PC; a poll that lands on the Pi during a
sub-second network blip reports the job exited (-1). Accepted.

## Pi→PC barrier: when it is due

`/rest/db/completion` for the desktop device costs ~2.9 s on the Pi, so it runs only when the Pi
committed since the last confirmed barrier. A PC that slept keeps what it had confirmed, so a
sleep or reboot alone owes nothing. Module-level state shared by every session in the Hermes
process (the only writer of Pi commits):

- `_pi_commits`: incremented on every Pi command that committed changes (any session).
- `_unscanned`: committed mirror paths not yet announced to Syncthing; a failed scan is reported
  and retried with the next commit or barrier.
- `_confirmed`: the `_pi_commits` the last successful barrier saw.

Before a PC command: probe (`true` over SSH); if `_pi_commits != _confirmed`, flush scans, run
`_wait_desktop_synced`, then record it. A probe that fails (exit 255 or timeout) unlinks the stale
ControlMaster sockets; with the port closed by then the PC fell asleep since `_ssh_up`: run on the
Pi instead (no wake). With the port open, retry once over a fresh connection, then fail.

## Concurrency guard

- `_pc_runs`: incremented before every PC command (any session). A Pi command stamps it at spawn
  and is not committed when it moved.
- `_pc_active`: PC commands running now. No Pi commit while it is non-zero: a Pi command spawned
  during a long PC command whose port closed meanwhile would otherwise pass both other checks.
- `_ssh_up` answering at commit time refuses the commit too (covers edits made on the PC directly).

A refused commit is discarded with a note to rerun. The bump happens after the probe, under the
commit lock, so it waits for a commit in flight and the barrier that follows scans its paths.
Wakes are serialised (`_wake_lock`): two commands that need the PC, from any sessions, send one WoL.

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
cwd back afterwards. A one-off cwd (a background poll's `/`) runs there and changes neither. On
the Pi a cwd missing from the mirror exits 126 and wakes; paths outside `desktop_path` are per
machine.
