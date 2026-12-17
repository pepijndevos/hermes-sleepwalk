# Design: Desktop → Pi Reverse Transition

> **Superseded** by [stateless-routing.md](stateless-routing.md): sessions no longer have phases.

**Status:** Implemented on this branch — always-on inside `PiEnvironment`, no config knob  
**Branch:** `reverse-transition` (based on `main` at `76c8b8c`)  
**Scope:** Allow an active sleepwalk session whose desktop has gone to sleep to fall back to the Pi for light work instead of waking the desktop via Wake-on-LAN.

---

## 1. Problem & Asymmetry

Today a sleepwalk session is one-way (`Pi -> Desktop`):

- If the desktop answers on SSH at session start, `SleepwalkProvider.create_environment()` returns a standalone `DesktopEnvironment`.
- Otherwise it returns a `PiEnvironment`. On the first command the Pi cannot run (or when the desktop wakes up / mirror is stale / background command), `PiEnvironment._switch()` caches a `DesktopEnvironment` in `self._desktop` and never clears it.
- When the desktop suspends mid-session, the next command enters `DesktopEnvironment._before_execute()`, whose `self._run_ssh("true", timeout=15)` probe fails (exit 255 or `TimeoutExpired`). `_before_execute()` unlinks stale ControlMaster sockets and unconditionally calls `_ensure_awake(self._cfg)`, sending a WoL packet and waking the PC even if the command is just `cat`, `rg`, or `git status`.

`PiEnvironment` already keeps all of its Pi-side machinery alive for the entire session (`_work_root`, the allowlist `bin/` dir, `env.sh`, `overlay_mount`, the `desktop_path` symlink, `_run_bash`, `_wait_for_process`, `_commit`, `_scan`); `PiEnvironment.cleanup()` only tears down `_work_root` at session end. Returning to the Pi therefore does not rebuild a Pi environment — it detaches `self._desktop` and resumes executing through `PiEnvironment` once viability guards pass.

---

## 2. Recommended Design

**Summary (as decided by the owner, superseding the original proposal):** Detect desktop sleep inside `DesktopEnvironment._before_execute()` (signalling `PiEnvironment.execute()` via a private `_DesktopAsleep` exception, mirroring `_NeedsDesktop`). The transition is **always-on inside `PiEnvironment`**: there is no `return_to_pi` config key, `plugin.yaml` is untouched, and `SleepwalkProvider.create_environment()` is unchanged, so desktop-born sessions are not wrapped.

Why no knob and no wrapping: `tools/terminal_tool_lifecycle.py:_cleanup_inactive_envs(300)` evicts environments inactive for more than five minutes, and the next command calls `ensure_task_env` → `create_environment` again, so the phase is re-decided after any idle gap. A session that starts desktop-born and then goes idle is rebuilt, and if the desktop has slept by then it comes back as a `PiEnvironment`. Wrapping desktop-born sessions therefore buys almost nothing, and always-on inside `PiEnvironment` is the simplest correct form. A standalone `DesktopEnvironment` — what `create_environment` returns when the desktop is awake — keeps waking: it is built with `fall_back=False`, so `_before_execute()` never raises `_DesktopAsleep`. That is why all 33 pre-existing tests pass unmodified.

One deviation from the plan below, corrections of two claims in this section's first draft, one correction from the independent re-review, and one nit from that review's approval of the fix:

- **No `_asleep` flag — the true reason.** The first draft claimed `_gen` subsumes it because "anything waiting notices that `self._gen` moved and bails". False: nothing waiting on `DesktopEnvironment._wake_lock` reads `_gen`; the only reader is the commit guard in `_wait_for_process`. The real cost of dropping the flag is that callers queued behind the first probe each pay their own probe (up to ~10 s each under ssh `ConnectTimeout`) before `_DesktopAsleep` reaches them. That is still acceptable — it happens once per sleep cycle, on the commands that discover the desktop slept — so phase state stays in `_desktop` and `_gen` and nowhere else, which is what the `PiEnvironment` docstring states.
- **The `cwd` workspace check is implemented, as §2.1 #6 specifies.** The first draft skipped it (`_can_return_cwd`), claiming `__init__` clamps `self.cwd` and a missing cwd exits 126 → `_NeedsDesktop`. Wrong on three counts: `_run_desktop` sets `self.cwd = desktop.cwd` unclamped, so a desktop-phase `cd /tmp` carries over; the terminal tool passes its recorded session cwd with `allow_cwd_fallback=not workdir`, under which a missing directory walks up to the nearest existing parent instead of exiting 126 (so `_NeedsDesktop` never fires); and `/tmp`-style cwds exist on the Pi, so commands would run against the Pi's real filesystem outside the overlay. The guard now runs on the reverse transition only, exactly as §2.1 #6 describes.

- **The residual `__del__` risk the first implementation accepted is closed structurally (independent re-review).** The first implementation accepted that a detached desktop's `__del__` → `cleanup()` sends `ssh -O exit` over the deterministic `user@host:port` ControlPath a successor shares, so it could close the successor's live master once — its in-flight command fails with 255 while the remote work, which has no pty, may still complete, and a rerun can apply non-idempotent work twice. Both premises of that acceptance were wrong, verified on the committed code: the successor's master is live as soon as `_switch` builds it (`SSHEnvironment.__init__` calls `_establish_connection()` with `ControlMaster=auto`, `ControlPersist=300`), and in exactly the race the identity check targets the last reference to the dead desktop is held by the *stale* command — its detach waits on `_commit_lock` until the switch finishes, drops the desktop when the handler's `except` block ends, and the cleanup runs on that thread while the successor serves the other command. The fix is structural, adding no state: `DesktopEnvironment` passes `probe_only=fall_back`, giving every detachable desktop its own socket path — the mechanism upstream uses for prompt probes "so its cleanup() can never close the agent's shared master" — so its cleanup, explicit or from `__del__`, iterates only its own socket family (`_control_sockets()`). The race test drives this path without any keep-alive reference: the stale cleanup fires mid-test and is asserted unable to name the successor's socket.
- **`probe_only` is used for its own-ControlPath effect only; the snapshot it also skips is restored explicitly (approval-review nit, owner's decision).** The `probe_only` early return in `SSHEnvironment.__init__` (ssh.py:142-143) skips `_detect_remote_home()`, remote dir setup, file sync and `init_session()`. Sync is already moot (`sync_files=False`), but the skipped snapshot left `_snapshot_ready=False`, so every command on a detachable desktop ran as `bash -l -c` (environment.py:739) while a standalone desktop's commands source the snapshot — a shell-parity difference the plugin did not want. `DesktopEnvironment.__init__` now calls `self.init_session()` explicitly after `super().__init__()` when `fall_back`: one extra SSH round-trip on the switch, exactly as before `probe_only`. `init_session()` depends on nothing the early return skipped — `cwd`, the snapshot timeout and the bash wrapper are all set by the base `__init__`, `_remote_home` is used only by the disabled sync paths, and the call is exception-guarded upstream, so a failed snapshot degrades to `bash -l` rather than breaking construction. The own-ControlPath effect is unaffected: the socket path is set before `_establish_connection()` runs.

The rest of this document — the trigger point, the viability guards (including `_can_return_cwd` and `_detach_desktop`'s identity check), the ABA generation counter — is implemented as written, with three departures: the `_asleep` flag above (queued waiters pay their own probe), the knob-specific work (`_parse_bool` / `plugin.yaml` / README-config-row), and §2.1 #8's explicit `desktop.cleanup()` on detach — not called, and not needed: a `fall_back` desktop is built with its own ControlPath (upstream's `probe_only` mechanism), so its `cleanup()` — whether called or later run by `__del__` after the session has moved on — can only close sockets no other session rides, never the master a successor shares at the deterministic `user@host:port` path.

### 2.1 Explicit Decisions (the 8 design questions)

#### 1. Trigger point → `DesktopEnvironment._before_execute()` raising `_DesktopAsleep`, caught in `PiEnvironment.execute()`

- **Why here instead of a pre-check in `PiEnvironment.execute()`:**
  1. **Zero overhead and zero `sshd` spam while awake.** Once on the desktop, `DesktopEnvironment._before_execute()` runs `self._run_ssh("true", timeout=15)` over the existing multiplexed `ControlMaster` Unix socket (no new TCP connection, ~2 ms). Probing `_ssh_up()` inside `PiEnvironment.execute()` before every desktop command would open and immediately close a raw TCP connection to port 22 on *every* command — flooding desktop `sshd` logs with `Did not receive identification string` / `Connection closed ... [preauth]` and risking OpenSSH `MaxStartups` (default `10:30:60`) or `fail2ban` under parallel tool calls.
  2. **Resistant to false positives.** Both the SSH `true` probe (`ServerAliveInterval=5`, `ServerAliveCountMax=2`, 15 s timeout) *and* a fresh TCP probe (`_ssh_up(self._cfg)`) must fail before declaring the desktop asleep. A transient 500 ms LAN/Wi-Fi hiccup cannot falsely drop the session onto the Pi mirror under a live desktop, and a dead ControlMaster while the desktop is still awake (`_ssh_up == True`) reconnects cleanly without WoL or fallback.
  3. **Reuses existing mechanisms verbatim.** Reuses `_before_execute()`'s `true` probe, `_wake_lock` serialization, `_synced = False`, and stale ControlMaster socket unlinking, and mirrors the existing `_NeedsDesktop` exception pattern between `PiEnvironment._wait_for_process()` and `PiEnvironment.execute()`.
  4. **Clean concurrency.** All concurrent desktop calls serialize on `DesktopEnvironment._wake_lock`. The first thread to observe `dead and not _ssh_up(self._cfg)` marks `self._asleep = True` and raises `_DesktopAsleep`; queued waiters immediately see `self._asleep` and raise `_DesktopAsleep` in 0 ms without a second 10–15 s SSH timeout or a competing `_ensure_awake()` call.
  5. **Clean separation of concerns.** `DesktopEnvironment._before_execute()` has signature `(self) -> None` (inherited from `BaseEnvironment`) and knows nothing about `command`, `cwd`, `_BG_RE`, `_commit_lock`, or Syncthing mirror freshness. All Pi-viability policy stays in one place: `PiEnvironment`.
- **Cost accepted:** On the single command that discovers the desktop went to sleep, detection takes the duration of `self._run_ssh("true", timeout=15)` (~3 s if `ControlPersist=300` already expired and ARP fails, up to 10 s under `ConnectTimeout=10` blackholing, or ~10–15 s if a half-open ControlMaster waits for `ServerAlive`). This is the exact same wait `_before_execute()` already pays today before WoL, and is paid once per sleep cycle.

#### 2. Viability guard → reuse `_why_not_pi()`, add `cwd` workspace check, `_BG_RE`, and a phase generation counter (`_gen`)

In exact evaluation order once `_DesktopAsleep` is caught and `self._desktop` is detached:

1. **Already re-switched (`self._desktop is not None`)**: Another thread already switched back to a new desktop while this thread was waking from `_wake_lock`. Skip Pi and delegate to `self._switch()`.
2. **Background command (`_BG_RE.search(command)`)**: Cannot run inside `PiEnvironment`'s `--pid --kill-child` namespace and cannot be committed. Must wake desktop.
3. **Working directory inside workspace and present in mirror (`_can_return_cwd(cwd)`)**: Both the session's `self.cwd` (last observed `desktop.cwd`) and the command's effective cwd (`cwd or self.cwd`) must be absolute paths whose `os.path.normpath(...)` is relative to `self._cfg["desktop_path"]`, *and* their corresponding mirror paths under `self._cfg["mirror_dir"]` must exist as directories (`os.path.isdir`). Otherwise refuse fallback and wake desktop. (See §2.1 #6.)
4. **Desktop awake / pending scans / stale mirror (`self._why_not_pi()`)** — reused **unmodified**:
   - `_ssh_up(self._cfg)` → `"desktop is awake"` (prevents editing under a desktop that just woke up).
   - `self._scan()` → flushes any pending `_unscanned` paths (expected empty after desktop phase, defensive if non-empty; refuses Pi if Syncthing scan fails).
   - `GET /rest/db/status` → refuses Pi if `needTotalItems > 0` or Syncthing API is unreachable/errored.
5. **Commit-lock & ABA generation guard (`self._commit_lock`, `self._lock`, `self._gen`)**:
   - **Lock order (preserved verbatim):** always acquire `self._commit_lock`, then `self._lock` (same order as `_switch()`).
   - **ABA bug introduced by two-way transitions:** Under one-way transitions, `self._desktop` moved `None -> Desktop` monotonically, so checking `self._desktop is not None` inside `PiEnvironment._wait_for_process()` prevented a pre-switch Pi command from committing after a switch. With two-way transitions (`None -> Desktop -> None`), a slow Pi command spawned *before* the switch could finish *after* the desktop slept and the session returned to Pi — seeing `self._desktop is None` and `not _ssh_up(cfg)` again and committing its stale pre-desktop overlay on top of newer synced files.
   - **Fix:** Maintain a monotonic integer `self._gen: int = 0` on `PiEnvironment`, incremented under `with self._commit_lock, self._lock:` on **both** `_switch()` and `_detach_desktop()`. Capture `gen = self._gen` under `with self._lock:` in `_run_bash()` before spawning `unshare` and attach `proc._sw_gen = gen`. In `_wait_for_process()`, reject the commit whenever `self._desktop is not None or self._gen != proc._sw_gen or _ssh_up(self._cfg)`.

#### 3. What must still wake → Wake, never fail

**Plain rule:** Every command that cannot safely run on the Pi **wakes the desktop** via `PiEnvironment._switch()` (`_ensure_awake()` + `_wait_desktop_synced()`). Sleepwalk never fails a command merely because the desktop is asleep; only genuine infrastructure failures (WoL non-zero exit, SSH timeout after `ssh_wait_timeout`, or Syncthing barrier timeout after `sync_wait_timeout`) raise `EnvironmentConnectionError`.

Specifically, all of the following still wake the desktop when it is asleep:
- **Background commands** (`_BG_RE.search(command)`).
- **Commands needing a non-allowlisted tool or non-executable script** (`_NeedsDesktop`: exit 127, exit 126 with `_cwd_marker`, or `_SW_CNF` tripped by `command_not_found_handle`, `command -v`, `type`, `hash`, `which`, `env`, `timeout`, `xargs`, `find -exec`). The Pi overlay upper dir is discarded, `_switch()` wakes the desktop, and the command runs once there.
- **Stale mirror or unhealthy Syncthing** (`_why_not_pi()` returns non-empty: `needTotalItems > 0`, `_scan()` failure, or Syncthing API error). `_switch()` wakes the desktop, and `_wait_desktop_synced()` still enforces the hard barrier (failing loudly with `EnvironmentConnectionError` if Syncthing remains unreachable, matching `test_syncthing_unreachable_never_runs_command`).
- **Out-of-workspace `cwd`** (or `desktop.cwd` missing from `mirror_dir`), including explicit `workdir` outside `desktop_path` and Hermes `ProcessRegistry` poll/kill calls (`cwd="/"`).

#### 4. Thrash → Naturally rate-limited by the desktop's idle timer; no synthetic policy needed

- While the desktop is awake, the session stays on the desktop for *all* commands (light and heavy alike). A reverse transition can only fire after the desktop's SSH connection dies **and** its SSH port stops answering — i.e., after the desktop has actually suspended.
- Normal suspend only happens after the desktop's OS idle timer expires (typically 10–30 minutes after `inhibit-exec` releases its idle block). Rapid alternating light/heavy commands never ping-pong because the desktop never sleeps between them.
- Even on a slow alternating cadence (heavy → idle suspend → light → heavy), reverse transition **never increases wake count**: the second heavy command would have woken the sleeping desktop regardless, whereas light commands in between now avoid waking it.
- **Flapping-network edge case:** If LAN/Wi-Fi drops for >15 s while the desktop is awake, `_before_execute()` times out and `_ssh_up()` fails, falling back to Pi; when the network returns, the next Pi command's `_why_not_pi()` sees `_ssh_up() == True` and returns to the desktop with **zero WoL** (`_ensure_awake()` skips `wol_command` when SSH already answers). Concurrent edits during a partition already share sleepwalk's existing new-session partition semantics (Syncthing `.sync-conflict-*` files, no silent deletion).
- **Decision:** Do not add a cooldown timer, hysteresis window, or command counter. A synthetic cooldown would only cause unnecessary wakes right after a manual suspend or delay recovery after sleep.

#### 5. Config knob or always-on? → Recommend `return_to_pi: bool` in `plugin.yaml` (default `false`)

**Arguments for always-on (no config key):**
- `plugin.yaml` currently has 18 keys, all infrastructure/path/timeout settings and zero feature flags.
- Matches sleepwalk's tagline (*"Let your PC sleep. Keep its power"*) without requiring users to discover an extra knob.
- Smaller diff (no `plugin.yaml`, `_load_cfg`, or README config table changes).

**Arguments for a `plugin.yaml` boolean (`return_to_pi`, default `false`):**
1. **Fixes desktop-born sessions without breaking existing tests.** `SleepwalkProvider.create_environment()` currently returns a standalone `DesktopEnvironment` when `_ssh_up(cfg)` is true at session start. Five existing tests assert `isinstance(create_environment(...), DesktopEnvironment)` under default config, and two of them (`test_desktop_exit_255_wakes_and_retries_once`, `test_real_sshd_keepalive_detects_sleep_and_rewakes`) assert that a light `echo` command wakes a sleeping desktop. Making reverse transition always-on for *all* sessions would break those 5 tests; keeping `create_environment()` unchanged while making reverse transition always-on only in `PiEnvironment` leaves desktop-born sessions unable to fall back (a confusing asymmetry for users who start chatting while their PC is on and walk away).
2. **Exact bit-for-bit neutral setting.** With `return_to_pi: false` as default, every existing code path — `create_environment()`, `DesktopEnvironment._before_execute()`, and `PiEnvironment.execute()` — behaves bit-for-bit identically to today. All 33 existing tests pass unmodified.
3. **Safe rollout and escape hatch for Q7's residual risk.** An owner who routinely suspends their desktop manually right after saving (before Syncthing announces edits) can keep `return_to_pi: false` for strict one-way semantics, while owners who want automatic fallback enable `return_to_pi: true` (or `SLEEPWALK_RETURN_TO_PI=1`). Once field-tested on the Pi, flipping the default to `true` is a 1-line follow-up (with the 2 desktop-sleep tests pinned to `SLEEPWALK_RETURN_TO_PI=0`).

**Recommendation:** Add `return_to_pi` (`type: bool`, `default: false`) to `sleepwalk/plugin.yaml`, add `"bool"` parsing to `_load_cfg()`, and document it in `README.md`. *(If the owner prefers zero new config keys and is happy restricting fallback to Pi-born sessions, Alternative 1 below is the exact drop-in choice.)*

#### 6. State handed back (`cwd`) → Preserve `self.cwd`; refuse fallback when outside `desktop_path` or absent from `mirror_dir`

- During desktop execution, `PiEnvironment.execute()` updates `self.cwd = desktop.cwd` after every call, and `_DesktopPaths._parse_cwd_marker()` already maps any `overlay_mount` path back to `desktop_path`.
- Crucially, Hermes' `tools/terminal_tool.py` *also* persists the session cwd independently in `_session_cwd` (`record_session_cwd`) and passes it back on subsequent calls via `env.execute(command, cwd=command_cwd, ...)`, while `ShellFileOperations._exec()` passes `cwd=env.cwd`, and `ProcessRegistry` background pollers/kills pass `cwd="/"`.
- **Why clamping an out-of-tree cwd to `desktop_path` is wrong:**
  1. Silently running `ls`, `git status`, or `rm` in `desktop_path` when the agent thinks it is in `/etc` or `/home/me/other-repo` breaks terminal semantics and risks destructive mistakes.
  2. Clamping `self.cwd` alone does not update Hermes' `_session_cwd`, so the very next `terminal_tool` call still passes `cwd="/etc"`.
  3. Running `ProcessRegistry` pollers (`cwd="/"`) on the Pi would read the Pi's empty `/tmp` instead of the desktop's `hermes_bg_*.pid` and falsely mark running jobs as exited `-1`.
- **Exact rule (`PiEnvironment._can_return_cwd(cwd)`):**
  - Check **both** `self.cwd` and `effective_cwd = cwd or self.cwd`.
  - Normalize each path (`os.path.normpath`). Require `os.path.isabs(p)` and `Path(p).is_relative_to(desktop_path)`. (Non-absolute paths like `"~"` evaluate to `/home/me` on the desktop — outside `desktop_path` — and therefore fail the check.)
  - Compute the relative path under `desktop_path` and verify `os.path.isdir(os.path.join(mirror_dir, rel))` for both. If `self.cwd` is inside `desktop_path` on the desktop (e.g., `/home/me/code/new-sub`) but that directory does not exist in `mirror_dir`, the desktop suspended before Syncthing announced it — refuse fallback and wake the desktop.
  - When refused: do **not** modify `self.cwd`; fall straight into `self._switch()`, which hands `self.cwd` verbatim to the new `DesktopEnvironment`.
  - Note: This check runs **only on the reverse transition** (not in ordinary Pi phase), so normal Pi-phase behavior — including `test_exit_126_switches_except_wrapper_cd_failure` (nonexistent subdir under `desktop_path` stays on Pi with exit 126) and `test_command_v_type_hash_missing_switches` (`command -v python3` with `cwd="/"` exercises `_SW_CNF`) — is completely unchanged.

#### 7. Sync direction and honesty → Accept the unannounced-edits residual risk (same assumption as README)

- **Pi → desktop barrier (`_wait_desktop_synced`):** Completely unchanged. Every forward switch flushes `_scan()`, wakes the desktop, validates `desktop_device_id`, and blocks until the desktop reaches `completion == 100`, `needItems == 0`, `needDeletes == 0`.
- **Desktop → Pi direction:** Best-effort via `GET /rest/db/status` (`needTotalItems == 0`) plus the `mirror_dir` cwd existence check.
- **Residual risk (in the owner's terms):** A sleeping desktop's Syncthing is frozen in RAM and cannot scan or announce files. Any change made on the desktop (by Hermes or by the owner) that desktop Syncthing **never announced to the Pi before suspend** stays invisible to the Pi — `/rest/db/status` still reports `needTotalItems == 0`. If the session falls back to the Pi in that window, reads see the pre-edit mirror copy, and writes to the same file create a Syncthing `.sync-conflict-*` pair once the desktop wakes (neither version is silently deleted, but manual cleanup is needed).
- **Mitigate or accept?** **Accept it**, documenting it plainly in `README.md` alongside the existing freshness assumption:
  - A hard desktop→Pi barrier is impossible without waking the desktop (which defeats the feature).
  - Under normal idle-suspend, the desktop's idle timeout (minutes) is much longer than Syncthing's fsWatcher debounce + LAN sync, so this primarily applies to manual/forced suspend immediately after a desktop write or a paused/crashed desktop Syncthing.
  - The design provides two narrow mitigations: rejecting `needTotalItems > 0` / Syncthing API errors, rejecting a `desktop.cwd` missing from `mirror_dir`, and keeping the feature behind `return_to_pi`. Deeper desktop-side mitigations (e.g., waiting for Syncthing before idle-inhibitor release) are listed under Follow-ups.

#### 8. Teardown → Clean detach of `self._desktop` under lock; the retired desktop's `cleanup()` is structurally harmless on its own ControlPath; fresh `_synced = False`

- `PiEnvironment._detach_desktop(desktop)`:
  1. Acquire `with self._commit_lock, self._lock:` (preserving the documented lock order).
  2. Identity check: `if self._desktop is not desktop: return` (makes concurrent `_DesktopAsleep` catches idempotent and prevents detaching a newly switched `DesktopEnvironment`).
  3. Set `self._desktop = None` and increment `self._gen += 1`.
  4. **No `cleanup()` call on detach** — this plan's step 4 (an explicit `desktop.cleanup()` outside the locks) is not implemented (§2's departure), and not needed: the retired desktop is built with its own ControlPath (`probe_only=fall_back`, upstream's probe mechanism), so `SSHEnvironment.cleanup()` — whether called explicitly or later run by `SSHEnvironment.__del__` — iterates only that instance's socket family (`_control_sockets()`), which `_before_execute()` already unlinked before raising `_DesktopAsleep`. It can never name the shared `user@host:port` socket a successor desktop rides, so the `ssh -O exit` it sends (bounded by `timeout=5`) can only hit sockets no other session uses. The weaker "cleanup skips already-gone sockets" argument alone would be false: once a successor has recreated the socket at the same fixed path, it exists again and `-O exit` would run against the successor's live master. `sync_files=False` means `_sync_manager` is `None`; no long-lived streams exist.
     - Dropping the last reference to `desktop` lets `SSHEnvironment.__del__` run that cleanup (inline on the dropping thread, or on the finalizer worker) and remove any private fallback `control_dir` (`_owns_control_dir`).
  5. Leave `PiEnvironment`'s own `_work_root`, `bin/`, `env.sh`, `overlay_mount`, and `desktop_path` symlink intact.
- **`_synced` barrier flag:**
  - `DesktopEnvironment._before_execute()` already sets `self._synced = False` as soon as `dead` is true.
  - Furthermore, the next forward transition (`PiEnvironment._switch()`) constructs a **brand-new** `DesktopEnvironment`, whose `__init__` initializes `self._synced = False`. Thus every Pi commit made while the desktop slept is guaranteed to be scanned (`_switch()` calls `_scan()`) and waited on by `_wait_desktop_synced()` before the desktop runs again.

---

### 2.2 Symbols Touched & Control Flow

#### Symbols touched

| File | Symbol | Change |
|---|---|---|
| `sleepwalk/plugin.yaml` | `config_schema.return_to_pi` | Add `type: bool`, `default: false`, description. |
| `sleepwalk/__init__.py` | `_parse_bool` (new helper) | Parse `bool` or string (`1/true/yes/on`, `0/false/no/off`); raise `EnvironmentConnectionError` on invalid string. |
| `sleepwalk/__init__.py` | `_load_cfg` | Handle `_SCHEMA[key]["type"] == "bool"` via `_parse_bool`; check `val is None or val == ""` so `False` is never treated as missing. |
| `sleepwalk/__init__.py` | `_DesktopAsleep` (new exception) | Private exception raised by `DesktopEnvironment._before_execute` when desktop is asleep and `wake_on_sleep` is `False`. |
| `sleepwalk/__init__.py` | `DesktopEnvironment.__init__` | Add keyword-only `wake_on_sleep: bool = True`; initialize `self._wake_on_sleep = wake_on_sleep`, `self._asleep = False`. |
| `sleepwalk/__init__.py` | `DesktopEnvironment._before_execute` | Short-circuit if `self._asleep`; on `dead`, after `_synced = False` and unlinking sockets, if `not self._wake_on_sleep and not _ssh_up(self._cfg)`: set `self._asleep = True` and `raise _DesktopAsleep`. |
| `sleepwalk/__init__.py` | `PiEnvironment.__init__` | Initialize `self._gen = 0`. |
| `sleepwalk/__init__.py` | `PiEnvironment._run_bash` | Capture `gen = self._gen` under `self._lock` before spawning `unshare`; set `proc._sw_gen = gen`. |
| `sleepwalk/__init__.py` | `PiEnvironment._wait_for_process` | Under `self._commit_lock`, guard commit with `self._desktop is not None or self._gen != proc._sw_gen or _ssh_up(self._cfg)`. |
| `sleepwalk/__init__.py` | `PiEnvironment._switch` | Under `self._commit_lock, self._lock`, increment `self._gen += 1`, pass `wake_on_sleep=not self._cfg["return_to_pi"]` to `DesktopEnvironment`, and sync `self.cwd = self._desktop.cwd`. |
| `sleepwalk/__init__.py` | `PiEnvironment._can_return_cwd` (new) | Verify both `self.cwd` and `cwd or self.cwd` are absolute paths under `desktop_path` whose mirror counterparts exist as directories. |
| `sleepwalk/__init__.py` | `PiEnvironment._detach_desktop` (new) | Under `self._commit_lock, self._lock`, if `self._desktop is desktop`: clear `self._desktop = None`, bump `self._gen += 1`; outside locks, best-effort `desktop.cleanup()`. |
| `sleepwalk/__init__.py` | `PiEnvironment._run_pi_if_viable` (new) | Shared Pi execution attempt: `_BG_RE` check → `_why_not_pi()` → `super().execute(..., yield_handler=None)` catching `_NeedsDesktop`; returns `dict` or `None` (logging the switch reason). |
| `sleepwalk/__init__.py` | `PiEnvironment.execute` | Delegate to `desktop = self._desktop` when set; catch `_DesktopAsleep` → `_detach_desktop(desktop)` → check `self._desktop is None` and `_can_return_cwd(cwd)` → `_run_pi_if_viable(...)`; fall through to `self._switch()` + `desktop.execute(...)` when Pi did not run. |
| `sleepwalk/__init__.py` | `SleepwalkProvider.create_environment` | When `_ssh_up(cfg)` and `cfg["return_to_pi"]`: construct `PiEnvironment(cfg, cwd, timeout)`, set `env.cwd = cwd or cfg["desktop_path"]`, call `env._switch()`, and return `env`. When `not cfg["return_to_pi"]`: unchanged (`DesktopEnvironment`). |

#### Control flow & guard order

```text
PiEnvironment.execute(command, cwd="", **kwargs)
│
├─ desktop = self._desktop
├─ if desktop is not None:
│   ├─ try:
│   │   └─ desktop.execute(command, cwd=cwd or self.cwd, **kwargs)
│   │       └─ DesktopEnvironment._before_execute()  [under desktop._wake_lock]
│   │           ├─ if self._asleep: raise _DesktopAsleep
│   │           ├─ dead = (_run_ssh("true", timeout=15).returncode == 255 or TimeoutExpired)
│   │           ├─ if dead:
│   │           │   ├─ self._synced = False
│   │           │   ├─ unlink self._control_sockets()
│   │           │   ├─ if not self._wake_on_sleep and not _ssh_up(self._cfg):
│   │           │   │   ├─ self._asleep = True
│   │           │   │   └─ raise _DesktopAsleep
│   │           │   └─ _ensure_awake(self._cfg)       # wakes if asleep & wake_on_sleep=True; no-op if _ssh_up=True
│   │           └─ if not self._synced:
│   │               └─ _wait_desktop_synced(self._cfg); self._synced = True
│   ├─ self.cwd = desktop.cwd; return res
│   └─ except _DesktopAsleep:
│       ├─ self._detach_desktop(desktop)              # lock(_commit_lock, _lock): clear _desktop, _gen += 1; unlock; cleanup()
│       ├─ if self._desktop is None:                  # another thread hasn't already re-switched
│       │   ├─ guard 1: not _BG_RE.search(command)
│       │   ├─ guard 2: self._can_return_cwd(cwd)     # self.cwd & (cwd or self.cwd) under desktop_path & exist in mirror_dir
│       │   ├─ guard 3: not self._why_not_pi()        # not _ssh_up, _scan() ok, needTotalItems == 0
│       │   └─ run super().execute(..., yield_handler=None)
│       │       ├─ ok / non-127 / interrupted -> commit (if _desktop is None and _gen == _sw_gen and not _ssh_up) & return res
│       │       └─ except _NeedsDesktop -> log reason, fall through to _switch()
│       └─ (fall through to _switch() below)
│
├─ elif self._desktop is None:                        # normal Pi phase (unchanged semantics)
│   ├─ guard 1: not _BG_RE.search(command)
│   ├─ guard 2: not self._why_not_pi()
│   └─ run super().execute(..., yield_handler=None)
│       ├─ ok -> commit & return res
│       └─ except _NeedsDesktop -> log reason, fall through to _switch()
│
└─ desktop = self._switch()                           # lock(_commit_lock, _lock): _scan(), _ensure_awake(), _gen += 1, new DesktopEnvironment
   res = desktop.execute(command, cwd=cwd or self.cwd, **kwargs)
   self.cwd = desktop.cwd
   return res
```

#### README sections to update (when implemented)

Using placeholder paths (`me@desktop`, `/home/me/code`, `/srv/code`, `/mnt/sleepwalk/code`) only:

1. **"How a session flows"** (step 3): note that with `return_to_pi: true`, if the desktop later sleeps, light commands fall back to the Pi instead of waking it, and heavy commands wake it again.
2. **"How it works (in detail)"** (items 1, 3, and 4): note `create_environment()` wrapping awake desktop in `PiEnvironment` when `return_to_pi: true`, and `DesktopEnvironment._before_execute()` falling back via Pi viability guards (`_why_not_pi`, workspace cwd, non-background) when SSH is down and `return_to_pi: true`.
3. **"Caveats"** ("Freshness assumption"): explicitly state that when `return_to_pi: true`, desktop edits never announced to Syncthing before suspend stay invisible to the Pi after a reverse transition (same assumption as session start, now also applying mid-session after desktop edits).
4. **"Configuration reference"**: add `return_to_pi` (`false`) to the key list.

---

## 3. Coherent Alternatives

### Alternative 1: Always-on in `PiEnvironment` only (no config knob, `create_environment()` unchanged)

Keep the exact same `_DesktopAsleep` mechanism in `DesktopEnvironment._before_execute()` and `_gen` / `_detach_desktop` / `_can_return_cwd` guards in `PiEnvironment`, but **drop `return_to_pi` from `plugin.yaml` and `_load_cfg()`**, leave `SleepwalkProvider.create_environment()` unchanged (returning a standalone `DesktopEnvironment` with `wake_on_sleep=True` when the desktop is awake at session start), and unconditionally pass `wake_on_sleep=False` from `PiEnvironment._switch()`.

- **What it buys:**
  - Zero new configuration surface (preserves `plugin.yaml`'s zero-feature-flag minimalism, no `_parse_bool`, no README config reference addition).
  - Works out of the box with zero user setup for every Pi-born session.
  - Still passes all 33 existing tests unmodified (every existing `DesktopEnvironment` sleep test starts with the desktop awake and still gets a standalone `DesktopEnvironment`), and keeps all concurrency and `sshd`-quietness properties of the recommended design.
  - Slightly smaller diff (~45–55 SLOC in plugin).
- **What it costs:**
  - **Session-origin asymmetry:** A conversation that started while the desktop was awake can *never* fall back to the Pi until Hermes' idle reaper (`TERMINAL_LIFETIME_SECONDS`) evicts the environment and starts a fresh one. Users experience unexplained inconsistency ("this chat woke my PC when it slept; yesterday's chat stayed on the Pi").
  - **No opt-out / neutral setting:** An owner who hits unannounced-edit surprises after manual suspends cannot disable reverse transitions without reverting code, and there is no neutral setting to toggle `PiEnvironment` back to one-way semantics.

### Alternative 2: Lazy pre-check in `PiEnvironment.execute()` (`DesktopEnvironment` untouched)

Leave `DesktopEnvironment` completely unmodified. Inside `PiEnvironment.execute()`, before delegating to `self._desktop` (when `return_to_pi` is true), check `not _BG_RE.search(command) and self._can_return_cwd(cwd) and not _ssh_up(self._cfg)`. If port 22 does not answer within 0.5 s, call `_detach_desktop(desktop)` and run the existing Pi-phase path (which runs `_why_not_pi()` and falls back to `_switch()` on stale mirror or `_NeedsDesktop`).

- **What it buys:**
  - **Fast sleep detection (~0.5 s)** on the first command after sleep, instead of waiting 3–15 s for SSH `ConnectTimeout` / `ServerAlive` inside `DesktopEnvironment._before_execute()`.
  - `DesktopEnvironment` stays 100% decoupled from `PiEnvironment` (zero changes to `DesktopEnvironment`).
- **What it costs:**
  - **Raw TCP probe on every awake desktop command:** Every command while the desktop is awake opens and immediately closes a TCP socket to port 22, spamming desktop `sshd` logs (`Connection closed ... [preauth]` / `Did not receive identification string`), adding a TCP handshake per call, and risking `sshd` `MaxStartups` or `fail2ban` throttling under parallel tool calls.
  - **False-positive fallback on transient network loss:** A single 0.5 s TCP timeout on Wi-Fi while the desktop is awake and its ControlMaster is still alive can erroneously drop to Pi and edit the mirror under a live desktop.
  - **Concurrent wake/cleanup race:** Because `PiEnvironment` cannot hold `_lock` across a long-running `desktop.execute()`, a concurrent thread that already entered `old_desktop.execute()` before `_detach_desktop()` can enter `old_desktop._before_execute()` and call `_ensure_awake()` (waking the PC) concurrently with `old_desktop.cleanup()` — fixing that requires an in-flight reference count or RW-lock around `desktop.execute()`, erasing any simplicity advantage over `_DesktopAsleep`.

---

## 4. Size Estimate

Target order of magnitude for the **Recommended Design** (not a hard cap):

| Component | Target SLOC | Notes |
|---|---:|---|
| `sleepwalk/plugin.yaml` | ~4 | `return_to_pi` boolean schema entry |
| `sleepwalk/__init__.py` | ~65–75 | `_parse_bool` + `_load_cfg`, `_DesktopAsleep`, `DesktopEnvironment._before_execute`, `PiEnvironment` (`_gen`, `_can_return_cwd`, `_detach_desktop`, `_run_pi_if_viable`, `execute`), `create_environment` |
| `tests/test_sleepwalk.py` | ~180–250 | ~10–11 real integration tests (overlayfs, real `sshd`, loopback Syncthing pair) |
| `README.md` | ~15–25 | Prose updates across 4 sections |
| **Total (code + tests)** | **~270** | Order of magnitude: ~70 SLOC plugin, ~200 SLOC tests |

*(Alternative 1 trims ~15–20 SLOC from plugin + manifest and ~30 SLOC from tests.)*

---

## 5. Baseline & Go/No-Go Check

### Baseline the implementation must beat

Executed on branch `reverse-transition` at `76c8b8c` with:

```sh
PYTHONPATH=$HOME/.hermes/hermes-agent uv run -q --no-project \
  --with psutil --with pyyaml --with ruamel.yaml --with jeepney --with httpx --with pydantic \
  --with python-dotenv --with requests --with packaging python -m unittest discover -s tests -v
```

**Observed baseline result:** **33 tests ran in 64.348 s — `OK` (33 passed, 0 failed, 0 skipped)**:
- `TestInhibitExec`: 4 passed
- `TestSleepwalk`: 25 passed
- `TestSyncthingBarriers`: 4 passed

Every existing test must remain green, unmodified.

### Cheap go/no-go check before writing code

Run these (~15 s total) before touching any code:

1. **Worktree & fast subset green:** Confirm `git status` is clean on `reverse-transition` and run the 3 most relevant existing tests (~15 s):
   ```sh
   PYTHONPATH=$HOME/.hermes/hermes-agent uv run -q --no-project \
     --with psutil --with pyyaml --with ruamel.yaml --with jeepney --with httpx --with pydantic \
     --with python-dotenv --with requests --with packaging python -m unittest \
     tests.test_sleepwalk.TestSleepwalk.test_plugin_validates \
     tests.test_sleepwalk.TestSleepwalk.test_desktop_exit_255_wakes_and_retries_once \
     tests.test_sleepwalk.TestSleepwalk.test_real_sshd_keepalive_detects_sleep_and_rewakes
   ```
   **No-go** if `test_real_sshd_keepalive_detects_sleep_and_rewakes` skips (means unprivileged `sshd` isn't available to test real ControlMaster sleep teardown) or fails.
2. **Hermes `plugin.yaml` `bool` schema support:** Confirm the target Hermes checkout accepts `type: bool` in `config_schema` (~1 s):
   ```sh
   PYTHONPATH=$HOME/.hermes/hermes-agent python3 -c \
     'from hermes_cli.plugins_manifest import _CONFIG_SCHEMA_TYPES; assert "bool" in _CONFIG_SCHEMA_TYPES'
   ```
3. **Loopback Syncthing binary present:** `command -v syncthing` exits 0 (ensures `TestSyncthingBarriers` runs rather than skipping).

---

## 6. Verification & Equivalence Strategy

### Equivalence test at the neutral setting (`return_to_pi: false`)

At `return_to_pi: false` (default, and explicitly with `SLEEPWALK_RETURN_TO_PI=0`), the plugin must reproduce current one-way semantics bit-for-bit. **All 33 existing tests pass unmodified**, and these specific existing tests carry the proof:

- `TestSleepwalk.test_awake_desktop_is_used_by_new_and_running_sessions` — `create_environment()` still returns `DesktopEnvironment` (not `PiEnvironment`) when SSH is up, preserves `cwd="/tmp"`, and a running `PiEnvironment` switches without WoL.
- `TestSleepwalk.test_desktop_exit_255_wakes_and_retries_once` — light `echo back-awake` on a sleeping desktop wakes via WoL (`_wol_count() == 1`).
- `TestSleepwalk.test_real_sshd_keepalive_detects_sleep_and_rewakes` — real `sshd` `SIGSTOP` + killed listener still detects sleep via `ServerAlive`, unlinks ControlMaster sockets, wakes via WoL, and executes `echo after-wake` on desktop.
- `TestSleepwalk.test_failed_barrier_after_reconnect_is_retried` — transient SSH failure while desktop is awake resets `_synced` and retries `_wait_desktop_synced` without WoL or Pi fallback.
- `TestSleepwalk.test_command_exiting_255_runs_once_without_retry` — exit 255 from the command itself never triggers sleep handling or retry.
- `TestSleepwalk.test_pi_command_running_at_switch_is_not_committed` & `test_concurrent_switching_calls_switch_once` — forward-switch commit-lock and discard invariants remain exact.
- `TestSleepwalk.test_command_v_type_hash_missing_switches` & `test_exit_126_switches_except_wrapper_cd_failure` — Pi-phase `cwd="/"` (`command -v python3`) and nonexistent subdir under `desktop_path` keep exact existing behavior.
- `TestSyncthingBarriers.test_pi_commit_reaches_desktop_before_desktop_runs` & `test_stale_mirror_switches_to_desktop` — real Syncthing forward barrier and stale-mirror switch remain unchanged.
- `TestSleepwalk.test_plugin_validates` — updated `plugin.yaml` passes Hermes' full plugin validator.

**One new test to close the existing suite's neutral-mode gap:**
- `test_return_to_pi_disabled_keeps_pi_born_session_on_desktop` — none of the 33 existing tests puts the desktop to sleep *after* a `PiEnvironment` has switched. Verify that with default config (and `SLEEPWALK_RETURN_TO_PI=0`), `Pi -> _switch() -> desktop sleeps -> echo hi` wakes the desktop a second time (`_wol_count() == 2`) and keeps `env._desktop` set.

### New integration tests worth writing

Follow the repo's existing real integration style (real overlayfs via `unshare -r`, real unprivileged `sshd`, real throwaway Syncthing pair on loopback — avoid mocking `_ssh_up` or `_syncthing`):

1. **`test_pi_born_session_falls_back_to_pi_on_sleep_and_commits`** (`TestSleepwalk`, `SLEEPWALK_RETURN_TO_PI=1`): Pi phase → heavy command wakes desktop (`_wol_count() == 1`) → simulate sleep (kill listener + `FAKE_SSH_FAIL_ONCE`) → light command (`cat sub/note.txt && echo back > pi.txt`) runs on Pi (reads `"from-mirror"`, commits `pi.txt` to `mirror_dir`, scans `pi.txt`, `env._desktop is None`, `_wol_count()` still `1`) → second light command runs straight on Pi without touching SSH.
2. **`test_desktop_born_session_falls_back_to_pi_on_sleep`** (`TestSleepwalk`, `SLEEPWALK_RETURN_TO_PI=1`): start with `_open_port()` → `create_environment()` returns `PiEnvironment` with `_desktop` populated and `_wol_count() == 0` → run desktop command → close port + `FAKE_SSH_FAIL_ONCE` → light command falls back to Pi (`_wol_count() == 0`, reads `"from-mirror"`, commits to `mirror_dir`).
3. **`test_real_sshd_sleep_falls_back_to_pi_and_rewakes_on_heavy`** (`TestSleepwalk`, `SLEEPWALK_RETURN_TO_PI=1`): real unprivileged `sshd` + real `ssh` ControlMaster (reusing `test_real_sshd_keepalive_detects_sleep_and_rewakes` setup) → run command on desktop → `SIGSTOP` sshd session child + kill listener → light command detects sleep via `ServerAlive`, unlinks ControlMaster sockets, falls back to Pi with `_wol_count() == 0` (or `1` if Pi-born) → subsequent heavy command (`no_such_tool || echo rewoke`) re-wakes real `sshd` and succeeds.
4. **`test_sleep_still_wakes_for_missing_tool_and_background`** (`TestSleepwalk`, `SLEEPWALK_RETURN_TO_PI=1`): after desktop sleeps, a missing-tool command (`echo x > discard.txt; no_such_tool || echo on-desk`) discards its Pi overlay (`discard.txt` absent from `mirror_dir`), wakes desktop, and runs once there; separately, a `terminal_tool(..., background=True)` call wakes desktop immediately and runs under `inhibit-exec`.
5. **`test_sleep_refuses_fallback_for_out_of_workspace_and_missing_mirror_cwd`** (`TestSleepwalk`, `SLEEPWALK_RETURN_TO_PI=1`): covers three cases after desktop sleeps: (a) session ran `cd /tmp` on desktop → next `pwd` wakes desktop and stays in `/tmp`; (b) session in `desktop_path`, command passes explicit `cwd="/"` or `cwd="/tmp"` → wakes desktop; (c) session ran `cd <desktop_path>/unannounced` where directory exists under `overlay_mount` (fake desktop) but NOT under `mirror_dir` → wakes desktop rather than failing `cd` on Pi.
6. **`test_transient_ssh_drop_while_awake_stays_on_desktop`** (`TestSleepwalk`, `SLEEPWALK_RETURN_TO_PI=1`): `_open_port()` stays open while `FAKE_SSH_FAIL_ONCE` triggers exit 255 in `_before_execute()` → reconnects to desktop without WoL (`_wol_count() == 0` after initial attach), does **not** fall back to Pi (`env._desktop is not None`), and runs on desktop (`"from-desktop"`).
7. **`test_concurrent_sleep_and_aba_commit_guard`** (`TestSleepwalk`, `SLEEPWALK_RETURN_TO_PI=1`):
   - Two threads execute concurrently right after desktop sleeps (one light, one needing desktop or both light) → single detach/cleanup, no double-wake, no unhandled errors.
   - **ABA test:** start a slow Pi command (`sleep 2 && echo stale > stale.txt`) in gen 0 → thread 2 switches to desktop (gen 1) → desktop sleeps → thread 3 runs a light command returning session to Pi (gen 2) *before* thread 1 exits → thread 1 finishes and sees `self._gen != proc._sw_gen`, discarding `stale.txt` with the `"moved to the desktop while this ran"` note!
8. **`test_return_to_pi_config_parsing`** (`TestSleepwalk`): verify `SLEEPWALK_RETURN_TO_PI` accepts `1`/`true`/`yes`/`on` and `0`/`false`/`no`/`off` (case-insensitive) and rejects bogus strings (e.g. `"maybe"`).
9. **`test_roundtrip_syncthing_barrier_after_return_to_pi`** (`TestSyncthingBarriers`, `SLEEPWALK_RETURN_TO_PI=1`, real loopback Syncthing pair): Pi commits `a.txt` → heavy command wakes desktop and reads `a.txt` → desktop writes `b.txt` and scans it so Pi pulls it → desktop sleeps → light command falls back to Pi (no WoL), reads `b.txt`, writes `c.txt` → heavy command wakes desktop again → fresh `DesktopEnvironment` (`_synced = False`) waits at `_wait_desktop_synced()` until `c.txt` arrives on desktop and reads `c.txt`.
10. **`test_stale_mirror_blocks_return_to_pi`** (`TestSyncthingBarriers`, `SLEEPWALK_RETURN_TO_PI=1`, real loopback Syncthing pair): while on desktop, create the unpullable-file condition (`needTotalItems > 0` on Pi, same setup as `test_stale_mirror_switches_to_desktop`), put desktop to sleep → light `cat sub/late.txt` refuses Pi fallback, wakes desktop, and reads `"late-from-desktop"`.

---

## 7. Follow-Ups (Out of Scope)

Items surfaced while analyzing the codebase that should be tracked separately rather than bundled into this change:

1. **`PiEnvironment.get_temp_dir()` during desktop phase.** *(Fixed: `PiEnvironment` now inherits the base `/tmp`, which exists on both sides — a phase-dependent answer would still race, since Hermes asks before the command that switches.)* Today `PiEnvironment.get_temp_dir()` unconditionally returns `str(self._work_root / "tmp")` (a Pi-local path such as `/srv/.sleepwalk/sleepwalk-.../tmp`), even after `_switch()`. When `ProcessRegistry.spawn_via_env()` spawns a background job on the desktop via a `PiEnvironment`, it passes that Pi path to `mkdir -p` on the desktop — which fails when the desktop lacks a writable `/srv/.sleepwalk`. Wrapping desktop-born sessions in `PiEnvironment` when `return_to_pi: true` makes this pre-existing quirk reachable from desktop-born sessions too. Fix separately: return `self._desktop.get_temp_dir()` (i.e. `"/tmp"`) when `self._desktop is not None` (or use `self._work_root / "tmp"` only for Pi's `TMPDIR` while inheriting `BaseEnvironment.get_temp_dir()`).
2. **Flipping `return_to_pi` default to `true`.** Once the owner has lived with `return_to_pi: true` on the Pi and confirmed the unannounced-edit tradeoff is acceptable in daily use, consider flipping the default to `true` (updating the 2 existing desktop-sleep tests to explicitly exercise `return_to_pi: false` or `DesktopEnvironment` directly).
3. **Narrowing the unannounced-edits window before desktop suspend.** Optional desktop-side hardening: lower `fsWatcherDelayS` on desktop Syncthing, or extend `inhibit-exec` (or a desktop systemd `sleep.target` pre-hook) to wait briefly for desktop Syncthing's local scan/push to go idle before releasing the inhibitor.
4. **Fast-path sleep detection when no ControlMaster socket exists.** After `ControlPersist=300` expires, probing `_ssh_up()` before `_run_ssh("true")` would cut sleep detection from 3–10 s to 0.5 s without adding `sshd` preauth spam while a ControlMaster is open. Deferred because `_FAKE_SSH` in tests does not create real socket files, so skipping `_run_ssh("true")` when no socket exists would diverge test and production paths.
5. **`ProcessRegistry` pollers after a forced manual suspend.** Normally `inhibit-exec` prevents idle suspend while any `nohup` background job is alive, and the poller's `cwd="/"` already refuses a reverse transition. In the narrow case where the user manually forces suspend during a background job *and* a foreground light command returns the session to Pi before the next 2 s poller tick, the poller's `log_delta_command` could run on the Pi unless `_BG_RE` (or an active-bg check) also recognizes poller commands. Low priority given `inhibit-exec`.
6. **Hermes `ShellFileOperations._command_cache` across phase switches.** Hermes caches tool-availability probes per `env` instance; currently benign because `ShellFileOperations` relies on allowlisted tools (`rg`, `find`, `grep`, `cat`, `sed`, `awk`), worth revisiting if Hermes later probes non-allowlisted tools.

---

## 8. Open Decisions for the Owner Before Implementation

1. **Recommended Design vs Alternative 1:** Do you want `return_to_pi: bool` in `plugin.yaml` (default `false`, opt-in, covering **both** Pi-born and desktop-born sessions), or **Alternative 1** (always-on, zero new config keys, Pi-born sessions only)?
2. **If keeping `return_to_pi`:** Should the initial default be `false` (all 33 existing tests pass unmodified; opt in via `return_to_pi: true` in `config.yaml`) or `true` (immediately active, at the cost of explicitly setting `SLEEPWALK_RETURN_TO_PI=0` in the 5 existing `DesktopEnvironment` tests — or scoping `create_environment()` out of v1)?
3. **`get_temp_dir()` follow-up (#1):** If enabling desktop-born wrapping under `return_to_pi: true`, confirm whether fixing `PiEnvironment.get_temp_dir()` for desktop background jobs should stay a separate follow-up PR or be pulled into the implementation PR.
