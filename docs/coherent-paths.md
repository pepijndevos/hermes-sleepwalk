# Coherent Paths for `hermes-sleepwalk`

**Status:** Design only (no implementation yet).
**Goal:** Make Pi-phase paths identical to desktop paths — overlay mounted directly at `desktop_path` (`/home/<user>/code`, no symlink, no `/mnt` detour) and persistent `HOME=/home/<user>` on the Pi — so Hermes's host-side file-tool resolution produces the exact paths the desktop uses, with **zero Hermes core changes** and no skill workarounds.

---

## 1. Problem & Root Cause

On stock Hermes (`0d1146454c` on the Pi), `SleepwalkProvider.is_container` is `False`, so `terminal_backends/workspace_paths.py` treats sleepwalk as a host-path backend:

1. **`Path.resolve()` follows the Pi symlink:** `_anchor()` calls `Path(p).resolve()` on the Pi host. Today `/home/pepijn/code -> /mnt/sleepwalk/code`, so `write_file` and find-and-replace `patch` resolve `/home/pepijn/code/foo` to `/mnt/sleepwalk/code/foo` and send that to the desktop, failing with `mkdir: /mnt/sleepwalk ... Permission denied`.
2. **`~` expands to `/config`:** `_expand_tilde()` calls `hermes_constants.get_subprocess_home()`, which returns `None` (no `/config/.hermes/home`) and falls back to `os.path.expanduser()` (`$HOME = /config`), never `/home/pepijn`.
3. **Skill crutch:** Agents have to remember heredoc workarounds and `/mnt/sleepwalk` re-`cd` rules from `hermes-sleepwalk/SKILL.md`.

---

## 2. Recommended Design

Mount a persistent `/config/home` directory onto `/home/<user>` once at container start, set `HOME=/home/<user>` (keeping `HERMES_HOME=/config/.hermes`), and mount sleepwalk's per-command overlay directly onto `/home/<user>/code`.

### 2.1 Mounts & Mount Namespaces

| Mount | Where it runs | Mount namespace | Source → Target | Lifetime & propagation |
|---|---|---|---|---|
| Persistent home | Add-on `run.sh` (container boot) | Container main ns (Hermes + all services) | `mount --bind /config/home /home/<user>` | Container lifetime; **private** (both `/` and `/config` are private in Docker/HAOS) |
| Per-command overlay | Plugin `PiEnvironment._run_bash` | Per-command `unshare --mount --propagation unchanged --pid --fork --kill-child` | `mount -t overlay overlay -o lowerdir=<mirror>,upperdir=<u>,workdir=<w>,redirect_dir=off,metacopy=off /home/<user>/code` | Single command; private (never leaks out of namespace) |
| Read-only mirror guard | Plugin `PiEnvironment._run_bash` | Same per-command `unshare` ns | `mount -o bind <mirror> <mirror>` then `mount -o bind,remount,ro <mirror>` | Single command; `/media/datadisk` is `rslave` (`master:1076`), never `shared` |

**Why `/home/<user>/code` is an empty mount point in the Hermes process's namespace (not a bind of `mirror_dir`):**

- `Path("/home/pepijn/code/repo/f.py").resolve()` (`strict=False`) walks `/home` (dir) → `/home/pepijn` (bind-mounted dir, not a symlink) → `/home/pepijn/code` (empty dir, not a symlink), stops at the missing `repo`, and returns `/home/pepijn/code/repo/f.py` verbatim.
- `PiEnvironment` and `DesktopEnvironment` inherit `uses_host_filesystem = False`, so `read_file`/`write_file`/`patch`/`search_files` all execute through `ShellFileOperations` → `env.execute()`, never host I/O: `_file_ops_uses_host_paths` is `False`, `_current_version_for_ops` returns `UNKNOWN`, `_target_regular_file_state` probes inside the backend, `_denied_or_directory_listing` skips host `os.path.isdir`, and `_special_file_kind` returns `None` on `ENOENT`.
- **Why NOT bind-mount `mirror_dir` onto `/home/<user>/code` in the main namespace:** (1) in Desktop phase the mirror can be stale or have different symlinks inside repos, which host `Path.resolve()` would dereference to wrong targets; (2) `/media/datadisk` is an `autofs` mount on HAOS (`mountinfo`: `autofs systemd-1`), so touching it in `run.sh` couples add-on boot to the data disk; (3) keeps accidental host-namespace writes away from the Syncthing mirror.
- **Known minor quirk (unchanged from today):** `tools/builtin/files/tracking.py:_check_not_found_cache` checks `os.path.exists(resolved_str)` on the host, so a file created via `terminal` immediately after a failed `read_file` can hit the short not-found cache TTL (`write_file`/`patch` invalidate it explicitly).

### 2.2 AppArmor Profile (`hermes_agent/apparmor.txt`)

Compare the 3 existing mount rules (commit `40bb971`, HAOS `apparmor_parser 3.1.7`) with the proposed 4 rules:

```diff
-  # sleepwalk: the per-command overlay at overlay_mount (mount -t overlay overlay ...).
-  mount fstype=overlay overlay -> /mnt/sleepwalk/**,
+  # sleepwalk: persistent user home bind-mounted once at container start
+  # (mount --bind /config/home /home/<user>).
+  mount options=(bind) /config/home/ -> /home/*/,
+  # sleepwalk: the per-command overlay directly on desktop_path (e.g. /home/<user>/code).
+  mount fstype=overlay overlay -> /home/*/**,
   # sleepwalk: bind mirror_dir onto itself (mount -o bind), then make that bind
   # read-only (mount -o bind,remount,ro, which repeats the mount's own flags).
   mount options=(bind) /media/datadisk/** -> /media/datadisk/**,
   mount options=(ro, remount, bind) options in (nosuid, nodev, noexec, noatime, nodiratime, relatime, strictatime) -> /media/datadisk/**,
```

- **Trailing slashes are load-bearing:** AppArmor kernel mount mediation canonicalizes directory source and target with trailing `/`; `/config/home/` and `/home/*/` compiled and verified with `apparmor_parser -Q -K -D rule-exprs` on HAOS 3.1.7 (`\x07/home/[^/\x00][^/\x00]*/\x00/config/home/\x00...\x0d`).
- **Narrow security delta:** Overlay target moves from `/mnt/sleepwalk/**` to `/home/*/**` (requires ≥ 2 segments under `/home/`, so cannot overmount `/home/` or `/home/<user>/`; still `fstype=overlay overlay` only). The single new bind rule pins the source to `/config/home/` and target to one level `/home/*/` with `options=(bind)` only — no remount, no move, no propagation change, no `proc`/`sysfs`/`tmpfs`, and `umount` remains denied.

### 2.3 `HOME` Change in `hermes-ha-addon` (`sleepwalk` branch)

Add an optional runtime add-on option in `hermes_agent/config.yaml` (so the public `sleepwalk` branch never hardcodes a username and defaults to legacy `/config` behavior):

```yaml
options:
  user_home: ""                     # e.g. "/home/pepijn"; empty keeps legacy HOME=/config
schema:
  user_home: "match(^/home/[a-zA-Z0-9._-]+$)?"
```

In `hermes_agent/run.sh` (early in Section 2, after reading options):

1. Separate add-on persistent storage (`ADDON_CONFIG_DIR="/config"`) from shell/process `HOME`:
   - `profile-init.sh`: use `ADDON_CONFIG_DIR="${ADDON_CONFIG_DIR:-$HOME}"` for `PROFILE_HOMES[]` and `PROFILE_MARKER[]` (defaulting to `$HOME` preserves every existing unit test unchanged).
   - `run.sh`: anchor `BREW_DIR`, `NODE_DIR`, `GO_DIR`, `CERTS_DIR`, `SRC_DIR`, `MARKER_FILE` to `$ADDON_CONFIG_DIR` (`/config`), keeping `HERMES_HOME=/config/.hermes` (and `brew-wrapper.sh` already uses `/config/.linuxbrew`).
2. When `USER_HOME` is non-empty (rejecting `/home/linuxbrew`):
   ```bash
   mkdir -p /config/home "$USER_HOME"
   mountpoint -q "$USER_HOME" || mount --bind /config/home "$USER_HOME"
   # OpenSSH reads /etc/passwd pw_dir, not $HOME; keep known_hosts persistent.
   python3 -c 'import pathlib, sys
   p = pathlib.Path("/etc/passwd"); h = sys.argv[1]
   lines = [f"root:x:0:0:root:{h}:/bin/bash" if l.startswith("root:") else l for l in p.read_text().splitlines()]
   p.write_text("\n".join(lines) + "\n")' "$USER_HOME"
   export HOME="$USER_HOME"
   ```
3. Dotfiles & every `HOME` consumer in the add-on:

| Consumer | Reads | Behavior with `HOME=/home/<user>` |
|---|---|---|
| `run.sh` / `profile-init.sh` | `ADDON_CONFIG_DIR` (`/config`) for infra & profiles; `$HOME` for `.bashrc`, `.profile`, `.tmux.conf` | `HERMES_HOME` stays `/config/.hermes`; `.hermes_profile` stays at `/config/.hermes_profile` (avoids putting `HASS_TOKEN` inside `~`); `$HOME/.bashrc` defaults `${HERMES_HOME:=/config/.hermes}` and sources `/config/.hermes_profile`. |
| Gateway, dashboard, desktop-backend, webapp | Inherit `HOME=/home/<user>`, explicit `HERMES_HOME=/config/.hermes` | Hermes `~` expansion uses `/home/<user>`; `gateway-launcher.py` masks both `Path.home()/.hermes` and `HERMES_HOME`. |
| `ttyd` / `tmux` / `start-hermes` | Inherit `HOME=/home/<user>`, `env HERMES_HOME=/config/.hermes` | Terminal opens in `/home/<user>`; `gh auth login` & `git config --global` need no `HOME=` prefix. |
| `git` & `gh` | `$HOME/.gitconfig`, `$HOME/.config/gh/` | Shared cleanly by Hermes, `ttyd`, and Pi commands (`pi_home` defaults to `/home/<user>`). |
| `ssh` (`SSHEnvironment` + `git`) | `/etc/passwd` `pw_dir` (ignores `$HOME`) | Updating root's `pw_dir` to `/home/<user>` makes `/home/<user>/.ssh/known_hosts` persistent (today `/root/.ssh/known_hosts` is ephemeral and lost on add-on update!). `sleepwalk`'s `ssh_key` stays at `/config/.ssh/sleepwalk_key`; git keeps `core.sshCommand` with `/usr/bin/ssh -i /home/<user>/.ssh/id_ed25519 -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new`. |
| `docker exec` | `Dockerfile` `ENV HOME=/config` | Note: ad-hoc `docker exec` inherits `ENV HOME=/config` unless invoked with `-e HOME=/home/<user>` (or if `Dockerfile` bakes `ENV HOME`, see §3). |

4. **Hermes `terminal.home_mode` guard:** In `hermes_constants.py:get_subprocess_home()`, if `/config/.hermes/home` ever gets created, `home_mode: auto` in a container switches `~` to `/config/.hermes/home`. Set `terminal.home_mode: real` in `/config/.hermes/config.yaml` so `get_subprocess_home()` always resolves to `HOME` (`/home/<user>`).
5. **Persistence across restarts & updates:** `/config/home` lives on HA's persistent `addon_config` volume (`/config`). On container restart or full add-on image rebuild, `run.sh` recreates `/home/<user>`, bind-mounts `/config/home`, and re-applies root's `pw_dir`. HA Supervisor's `backup_exclude` matches `.cache` and `.npm` at any depth (`Path.match`), so `/config/home/.cache` and `/config/home/.npm` are already excluded without changing `backup_exclude`.

### 2.4 Plugin Changes (`hermes-sleepwalk`)

- **`sleepwalk/plugin.yaml`:** Remove `overlay_mount` (breaking in 0.1.0; update `desktop_path` description to "Real workspace path on the desktop; also the Pi-phase overlay mount point"). Keep `pi_home` optional (default `dirname(desktop_path)` = `/home/<user>`, now persistent!).
- **`sleepwalk/__init__.py`:**
  - **Delete `_DesktopPaths`** — `pwd -P` and `realpath` already report `desktop_path` directly.
  - **Delete symlink creation** (`os.symlink(mnt, desktop)`). Replace with:
    ```python
    if os.path.islink(desktop) or (os.path.lexists(desktop) and not _isdir(desktop)):
        raise EnvironmentConnectionError(
            f"desktop_path {desktop} must be a directory, not a symlink or file"
        )
    os.makedirs(desktop, exist_ok=True)
    ```
    Refusing symlinks catches a leftover pre-migration `/home/pepijn/code -> /mnt/sleepwalk/code` loudly.
  - Mount the overlay directly at `cfg["desktop_path"]` in `_run_bash()`.
  - Check `_shared_mount` on `(desktop, mirror)` instead of `(os.path.dirname(mnt), mirror)` (verifies `/home/<user>` bind mount is private).
  - Remove `overlay_mount` from `_load_cfg`, `pi_home` containment check, and `is_available()`.
- **`tests/test_sleepwalk.py`:** Drop `self.mnt` and `SLEEPWALK_OVERLAY_MOUNT`; copy fake desktop tree directly to `self.desktop` (Pi overlay shadows it privately per command); replace `test_desktop_path_symlink_to_overlay_mount` with a direct-mount + symlink-refusal test asserting `readlink -f hello.txt` and `pwd -P` return `self.desktop` paths; add a `~`-path check.
- **`README.md`:** Remove `overlay_mount` from config example/reference, delete "Reverse path (optional)" desktop `/mnt/sleepwalk` symlink step and "Paths under `/mnt`" caveat, update HA container section (`user_home`, new AppArmor rules, `terminal.home_mode: real`, `checkpoints.enabled: false`), drop `BaseEnvironment._parse_cwd_marker` from "Hermes internals used".
- **Pi `hermes-sleepwalk/SKILL.md` lines that become obsolete:**
  - Under *Working through the backend*: delete the `/mnt/sleepwalk/...` re-`cd` sentence, the `desktop_path is a symlink` `find /` note, and the entire **File-tool paths are resolved on the Hermes host...** paragraph (including the heredoc write workaround).
  - Under *Pi-side setup*: replace `pi_home: /config`, `/config/code -> /home/pepijn/code`, `/config/.config/gh`, `/config/.gitconfig`, `/config/pi-home/.ssh` notes with `pi_home` omitted (default `/home/pepijn`, backed by `/config/home`).

### 2.5 Checkpoints (Hermes `/rollback`)

**Recommendation: Explicitly disable checkpoints in `/config/.hermes/config.yaml` (config, not code):**

```yaml
checkpoints:
  enabled: false
```

Upstream Hermes already defaults `checkpoints.enabled` to `False` (and `/config/.hermes/checkpoints` does not exist on the Pi today), but setting it explicitly guards against `--checkpoints` or future default changes. Because `SleepwalkProvider.is_container` is `False`, `CheckpointManager` runs `git` in the Hermes host namespace where `/home/<user>/code` is an empty mount point: snapshots capture nothing, and `/rollback` would write files into `/config/home/code` under the overlay instead of touching the mirror or desktop. Use `git` inside the workspace for rollback.

---

## 3. Alternatives Considered

| Aspect | **Recommended: `/config/home` bind → `/home/<user>` (`user_home` option)** | **Alt A: Bind `/config` itself → `/home/<user>`** | **Alt B: Upstream Hermes path-isolation (`fix/write-remote-path`)** |
|---|---|---|---|
| Mechanism | Add-on binds clean `/config/home` onto `/home/<user>`, sets `HOME=/home/<user>`; overlay on `desktop_path` | `mount --bind /config /home/<user>`, `HOME=/home/<user>`; overlay on `desktop_path` | Keep `/mnt/sleepwalk` symlink + `HOME=/config`; patch Hermes `workspace_paths.py` to skip `resolve()` & use `plugin_sandbox_home` |
| Pros | Clean `~`; zero Hermes core changes; no secrets/internals in `~`; `pwd -P`/`realpath` match desktop; no username in git | Zero credential/dotfile migration; zero `run.sh`/`profile-init.sh` infra-path edits | No add-on AppArmor/`HOME` change; auto-refuses checkpoints in Hermes core |
| Cons | One-time migration of `.gitconfig`/`.config/gh`/`.ssh`; `docker exec` needs `-e HOME=/home/<user>` (unless `Dockerfile` bakes `ENV HOME`) | Leaks `~/.hermes/.env`, `~/.certs/ca.key`, `~/.hermes_profile` into `~`; `/home/<user>/.hermes` aliases `/config/.hermes` under a different path (bypasses `HERMES_HOME` prefix guards) and collides with desktop's `~/.hermes` | Requires merging/carrying Hermes core patch; current prototype maps `~` to `provider.default_cwd` (`/home/pepijn/code`), turning `~/code/x` into `/home/pepijn/code/code/x`; `/mnt/sleepwalk` still leaks in `realpath`/`pwd -P` |

*(Minor variant of Recommended: bake `ENV HOME=/home/pepijn` into `Dockerfile` instead of a `user_home` option — gives `docker exec` the right `HOME` automatically, at the cost of hardcoding a personal username in the public `sleepwalk` branch.)*

---

## 4. Migration Plan (Ordered & Reversible)

Every step keeps old files in `/config` until verification passes; rollback is restoring the previous add-on build + `config.yaml` + plugin commit.

1. **Stage persistent home on the Pi** (while current add-on is running, no live impact):
   - Copy (not move) `/config/.gitconfig`, `/config/.config/gh`, `/config/.bashrc`, `/config/.profile`, `/config/.tmux.conf`, and `/config/pi-home/.ssh/{id_ed25519,id_ed25519.pub}` into `/config/home/` (preserve modes: `700` on `.ssh` and `.config/gh`, `600` on private keys & `hosts.yml`).
   - Merge `/config/pi-home/.ssh/known_hosts` + `/root/.ssh/known_hosts` into `/config/home/.ssh/known_hosts`.
   - Update `/config/home/.gitconfig`: change `core.sshCommand` key/known_hosts paths from `/config/pi-home/.ssh/...` to `/home/pepijn/.ssh/...`.
   - Update `/config/home/.bashrc`: set `${HERMES_HOME:=/config/.hermes}` and source `/config/.hermes_profile`.
2. **Deploy add-on update (`hermes-ha-addon`, `sleepwalk` branch):**
   - Commit `apparmor.txt`, `config.yaml`, `translations/en.yaml`, `profile-init.sh`, `run.sh`, tests; bump version (`1.3.17-sleepwalk2`).
   - Set `user_home: /home/pepijn` in HA add-on config, rebuild & restart add-on.
   - Confirm in container: `mountpoint /home/pepijn`, `grep ^root: /etc/passwd` shows `/home/pepijn`, gateway `HOME=/home/pepijn` and `HERMES_HOME=/config/.hermes`, `/home/pepijn/code` does not exist yet or is not a symlink.
3. **Update `hermes-sleepwalk` & Hermes config:**
   - Commit plugin changes (`sleepwalk/__init__.py`, `plugin.yaml`, `tests/`, `README.md`), run full unit suite, pull into `/config/hermes-sleepwalk`.
   - Edit `/config/.hermes/config.yaml`: remove `overlay_mount` and `pi_home` from `plugins.entries.sleepwalk.settings`; set `terminal.home_mode: real`; add `checkpoints: { enabled: false }`.
   - Restart add-on (or start a `/new` session after removing any stale `/home/pepijn/code` symlink).
4. **Post-verification cleanup:**
   - Remove obsolete `/config/code` symlink, `/config/pi-home`, old `/config/.gitconfig` & `/config/.config/gh`, and (if created) the desktop's `/mnt/sleepwalk/code` symlink.
   - Trim obsolete lines from `/config/.hermes/skills/software-development/hermes-sleepwalk/SKILL.md`.
5. **Rollback (if needed before step 4):** Checkout prior `hermes-sleepwalk` commit, restore `overlay_mount`/`pi_home` in `config.yaml`, clear `user_home` (or revert add-on branch to `40bb971`), restart add-on. Original `/config` files were never deleted.

---

## 5. Verification Plan (Real Session on the Pi)

Run in a **fresh conversation (`/new`)** while the desktop is asleep:

1. **Pi phase — paths & file tools:**
   - `terminal`: `uname -m; echo "HOME=$HOME"; pwd -P; readlink -f ~/code` → `aarch64`, `HOME=/home/pepijn`, `/home/pepijn/code`, `/home/pepijn/code`.
   - `write_file` to `~/code/hermes-sleepwalk/.sw-verify-tilde` and `/home/pepijn/code/hermes-sleepwalk/.sw-verify-abs` → both succeed, `resolved_path` starts with `/home/pepijn/code/`, commits appear in `/media/datadisk/code/hermes-sleepwalk/`.
   - `patch` (find-and-replace) both files using `~` and absolute paths; `read_file` both back with both path forms → content matches.
   - Confirm Pi host namespace still sees empty `/home/pepijn/code`: `docker exec ... ls -A /home/pepijn/code` is empty.
2. **Pi phase — `git` / `gh` credentials & SSH push:**
   - `terminal`: `uname -m; gh auth status` → `aarch64`, authenticated via `/home/pepijn/.config/gh/hosts.yml`.
   - `terminal`: `uname -m; git -C ~/code/hermes-sleepwalk ls-remote origin HEAD` (and a dry-run push `git push --dry-run`) → `aarch64` (does NOT wake desktop), succeeds using `/home/pepijn/.ssh/id_ed25519` and `/home/pepijn/.ssh/known_hosts`.
3. **Desktop phase — wake, sync barrier, and file tools:**
   - Trigger switch with a non-allowlisted command (`python3 -c "import platform; print(platform.machine())"`) → desktop wakes, prints `x86_64`, `.sw-verify-*` files are present on the desktop via Syncthing barrier.
   - `write_file`, `patch`, and `read_file` on both `~/code/hermes-sleepwalk/.sw-verify-tilde` and `/home/pepijn/code/hermes-sleepwalk/.sw-verify-abs` → all succeed with `resolved_path` under `/home/pepijn/code/` (zero `/mnt/sleepwalk` errors!). Clean up the two `.sw-verify-*` files.
4. **Persistence across add-on restart:**
   - Restart the HA add-on (and ideally trigger a rebuild).
   - Verify `mountpoint /home/pepijn`, `/home/pepijn/.ssh/known_hosts` intact (no host-key re-prompt for desktop or GitHub), `gh auth status` & `git config user.email` intact, and `/config/.hermes/checkpoints` not created.

---

## 6. Size Estimate & Follow-ups

| Repo | Files | Estimated SLOC |
|---|---|---|
| `ha-apps/hermes-ha-addon` (`sleepwalk`) | `apparmor.txt`, `config.yaml`, `translations/en.yaml`, `profile-init.sh`, `run.sh`, `tests/` | ~95 prod / ~40 test |
| `hermes-sleepwalk` | `sleepwalk/__init__.py`, `plugin.yaml`, `tests/test_sleepwalk.py`, `README.md` | net **-15** code / ~45 test+doc |
| `hermes-agent` | *(none)* | **0** |
| Pi runtime state | `/config/.hermes/config.yaml`, `hermes-sleepwalk/SKILL.md` | ~-20 net |

**Separate follow-ups (out of scope here):**
- **Upstream `fix/write-remote-path` interaction:** If Hermes merges `fix/write-remote-path` (`7f1fd5d5da`), `_stamp_sandbox_home` currently binds `~` to `provider.default_cwd` (`/home/pepijn/code`), which would turn `~/code/x` into `/home/pepijn/code/code/x`. Upstream should separate `sandbox_home` from `default_cwd` (or allow `None` to fall back to `HOME`).
- **Desktop → Pi transition:** Returning to Pi phase after the desktop goes back to sleep (separate plugin feature).
- **Non-HA containers / rootless setups:** Documenting `--mount type=bind` for plain Docker users outside HA Supervisor.
