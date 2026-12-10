# Workstation Suite — Complete Manual

**Version 1.0.0 · Fedora Linux · GNOME · zsh · 100% local**

This is the full reference for every tool, command, option, config key, file, and internal
function in `workstation-suite`. If you only read one section, read
[Start here](#start-here).

- Manual file: `~/Projects/workstation-suite/MANUAL.md`
- Read it in a terminal: `ws manual` (press `q` to quit)
- Print it: `ws manual --print`

---

## Contents

1. [What this is](#1-what-this-is)
2. [Start here](#start-here)
3. [How the pieces start](#3-how-the-pieces-start)
4. [Install, update, stop, remove](#4-install-update-stop-remove)
5. [Files, config, and database](#5-files-config-and-database)
6. [Shared CLI commands](#6-shared-cli-commands)
7. [Guardian — personal SOC](#7-guardian--personal-soc)
8. [Guardian Panel — GNOME extension](#8-guardian-panel--gnome-extension)
9. [Network Flight Recorder](#9-network-flight-recorder)
10. [Honeytoken Tripwire](#10-honeytoken-tripwire)
11. [Context Workspaces](#11-context-workspaces)
12. [Auto Lab Journal](#12-auto-lab-journal)
13. [JARVIS Shell — local AI](#13-jarvis-shell--local-ai)
14. [Terminal Time Machine](#14-terminal-time-machine)
15. [JARVIS Voice](#15-jarvis-voice)
16. [Rot Radar](#16-rot-radar)
17. [Self-Healing Devbox](#17-self-healing-devbox)
18. [Screenshot helper](#18-screenshot-helper)
19. [Shell integration reference](#19-shell-integration-reference)
20. [Complete CLI index](#20-complete-cli-index)
21. [Troubleshooting](#21-troubleshooting)
22. [Security and privacy model](#22-security-and-privacy-model)
23. [File map and customization](#23-file-map-and-customization)

---

## 1. What this is

`workstation-suite` is ten local-first developer and security tools wrapped around one CLI:
`ws`. There is no cloud service, no account, no telemetry, and no API key. The only AI is a
local [Ollama](https://ollama.com) model (`mistral` by default) listening on
`http://127.0.0.1:11434`.

| Tool | One-line purpose | Runs as |
|---|---|---|
| **Guardian** | Personal SOC: baseline the machine, score posture, alert on changes, panic mode | user daemon (30s loop) |
| **Guardian Panel** | Top-bar shield with score, events, and actions | GNOME extension |
| **Network Flight Recorder** | Remember every connection with bytes, process, and new-endpoint alerts | user daemon (5s loop) |
| **Honeytoken Tripwire** | Decoy credentials + canary documents; alert on touch or mass modification | user daemon (inotify) |
| **Context Workspaces** | Names for desktops + regex rules that route windows automatically | GNOME extension + CLI |
| **Auto Lab Journal** | Every command, note, and screenshot → searchable daily Markdown report | zsh hooks + CLI |
| **JARVIS Shell** | `??`, `fix`, `explain`: local AI with Fedora-aware prompts | on demand |
| **Terminal Time Machine** | Shadow-git snapshot before risky commands; `oops` to restore | zsh hook + CLI |
| **JARVIS Voice** | Push-to-talk → local STT → intent → confirmed action | on demand |
| **Rot Radar** | Dead functions, unused dependencies, unused env keys, orphan flags | on demand |
| **Self-Healing Devbox** | Health scan, safe repairs, stale dev-port killer | on demand |
| **Screenshot helper** | Wayland/XDG-portal region capture, optional OCR | on demand |

### Design rules

- **Local only.** Guardian reads local kernel/system state; AI talks only to `127.0.0.1`.
- **No root daemons.** All three services are systemd *user* services.
- **Destructive actions are gated.** Restores, port kills, firewall panic, and risky voice
  commands all ask first. `ws guardian panic` is intentionally immediate (it is a panic button).
- **No heavy frameworks.** Python standard library plus PyGObject for screenshots/keybindings.
- **Your project repo is never modified by snapshots.** Time Machine uses separate bare repos.

---

## Start here

After installation, daily use needs **nothing started manually** — the services and shell
hooks start themselves. The one-time steps:

```bash
# 1. Open a NEW terminal (loads aliases, journal hooks, risky-command snapshots)
# 2. Log out and back in once (GNOME loads new Wayland extensions at login)
# 3. Verify
ws status
ws heal
```

The three most useful commands:

```bash
ws status                 # everything at a glance
ws guardian status        # security posture
ws journal report         # what did I do today?
```

If something looks wrong:

```bash
ws heal                   # diagnose
ws heal --fix             # repair safe things
```

---

## 3. How the pieces start

The suite has four independent startup paths. You do not start them by hand.

### 3.1 Three systemd user services

Installed to `~/.config/systemd/user/` and enabled at login:

| Unit | Command it runs | Loop |
|---|---|---|
| `workstation-guardian.service` | `~/.local/bin/ws guardian daemon` | every 30s (configurable) |
| `workstation-netrec.service` | `~/.local/bin/ws netlog daemon` | every 5s |
| `workstation-honey.service` | `~/.local/bin/ws honey daemon` | inotify event stream |

Each daemon takes a non-blocking `flock` (`~/.local/state/workstation-suite/<name>.lock`) so a
second copy exits instead of duplicating data. They restart automatically on failure
(`Restart=on-failure`, `RestartSec=5`) and run with `NoNewPrivileges=yes` and `Nice=10`. Each
also installs a local `_stop` handler for SIGTERM/SIGINT that ends the loop and releases the
lock.

```bash
systemctl --user status workstation-guardian workstation-netrec workstation-honey
systemctl --user restart workstation-guardian       # after code changes
journalctl --user -u workstation-guardian -f        # live log
```

### 3.2 zsh hooks

`install.sh` copies `zsh/ws.zsh` to `~/.config/workstation-suite/ws.zsh` and adds one `source`
line to `~/.zshrc`. Every interactive zsh then:

- records each command in `preexec`, and exit code/duration/cwd in `precmd`;
- takes a Time Machine snapshot before risky commands;
- defines shortcuts (`??`, `fix`, `oops`, `report`, …).

Open a new terminal (or `source ~/.config/workstation-suite/ws.zsh`) after installation.

### 3.3 GNOME Shell extensions

`install.sh` copies two extension directories to
`~/.local/share/gnome-shell/extensions/` and adds their UUIDs to
`org.gnome.shell enabled-extensions` using `scripts/enable-extensions.py`. GNOME on Wayland
only scans for new extension directories at login, so **log out and back in once**. This is a
GNOME limitation, not a suite bug.

### 3.4 On-demand processes

AI, voice, screenshots, Rot Radar, health checks, and Time Machine CLI actions run only when
you invoke them. Ollama is started on demand by `ws ai` / `ws voice` if it is not already up.

### 3.5 Startup order at login

```
systemd --user ──► guardian daemon ──► baseline/status JSON + SQLite
               ├─► netrec daemon   ──► ss every 5s → SQLite
               └─► honey daemon    ──► inotifywait → SQLite + notifications
GNOME Shell    ──► Guardian panel (reads status JSON every 5s)
               └─► Workspaces panel (reads workspaces.json every 5s, exports D-Bus)
zsh            ──► journal TSV + last_command.tsv + snapshots on risky commands
```

---

## 4. Install, update, stop, remove

### 4.1 Requirements

Required on Fedora:

```bash
sudo dnf install python3 git iproute inotify-tools libnotify zsh
```

Python 3.10+ and PyGObject (`python3-gobject`) are present on a normal GNOME Fedora install
and are needed for screenshots and the keybinding/enable scripts.

Optional extras:

| Package/tool | Enables | Install |
|---|---|---|
| `tesseract` | OCR for screenshots | `sudo dnf install tesseract` |
| `whisper.cpp` (`whisper-cli`) + model | speech-to-text | see [Voice](#15-jarvis-voice) |
| `zenity` | graphical prompts for voice | `sudo dnf install zenity` |
| `spd-say` | spoken replies | `sudo dnf install speech-dispatcher` |
| `wl-clipboard` (`wl-copy`) | clipboard clearing in panic; `fix` context | `sudo dnf install wl-clipboard` |
| `docker` | Self-Healing container checks | Docker's Fedora repo |
| `gnome-screenshot`, `spectacle`, or `grim`+`slurp` | fallback screenshot backends | `sudo dnf install ...` |

### 4.2 First install

```bash
cd ~/Projects/workstation-suite
bash install.sh --keybindings
```

What it does, in order:

1. Symlinks `bin/ws` → `~/.local/bin/ws` and makes it executable.
2. Runs `ws init` (configs, baseline, honeytokens, workspace defaults, first network sample).
3. Copies the zsh hook and appends the `source` line to `~/.zshrc` (once).
4. Installs and starts the three user services.
5. Copies both GNOME extensions and enables them in GNOME settings.
6. Installs custom keybindings if `--keybindings` is given.

Options:

| Option | Effect |
|---|---|
| `--keybindings` | install `Super+Shift+V/G/J` |
| `--no-services` | skip systemd units |
| `--no-extensions` | skip GNOME extensions |
| `--no-shell` | skip zsh integration |
| `-h`, `--help` | show usage |

### 4.3 Verify

```bash
ws status
ws heal
ws voice status
ws netlog status
ws guardian status
ws workspace status
```

Expected: Guardian green or amber with an explanation, services `on`, fresh network samples,
voice backend `whisper.cpp`, workspace extension reachable after login.

### 4.4 Update after editing the code

`~/.local/bin/ws` is a symlink to the checkout, so Python changes are live immediately.
Shell-hook changes need a copy + a new terminal:

```bash
install -Dm644 zsh/ws.zsh ~/.config/workstation-suite/ws.zsh
exec zsh
```

Extension changes need a copy and a Shell reload/login:

```bash
cp -f gnome-extensions/guardian@chiragk/*.{js,json} ~/.local/share/gnome-shell/extensions/guardian@chiragk/
# then log out/in (Wayland), or on X11: Alt+F2, type r, Enter
```

Restart daemons after changing daemon code:

```bash
systemctl --user restart workstation-guardian workstation-netrec workstation-honey
```

### 4.5 Stop / start

```bash
# stop temporarily
systemctl --user stop workstation-guardian workstation-netrec workstation-honey

# start again
systemctl --user start workstation-guardian workstation-netrec workstation-honey

# disable at login
systemctl --user disable workstation-guardian workstation-netrec workstation-honey

# re-enable at login
systemctl --user enable workstation-guardian workstation-netrec workstation-honey
```

CLI tools keep working while daemons are stopped; they just have no fresh background data.

### 4.6 Uninstall

```bash
bash uninstall.sh          # removes launcher, units, extensions, hooks; keeps data
bash uninstall.sh --purge  # also deletes config, state, DB, reports, snapshots, decoys
```

The project checkout itself is never deleted.

---

## 5. Files, config, and database

### 5.1 Paths

| Purpose | Path | Env override |
|---|---|---|
| Config | `~/.config/workstation-suite/` | `XDG_CONFIG_HOME` |
| Runtime state | `~/.local/state/workstation-suite/` | `XDG_STATE_HOME` |
| Reports, snapshots, decoys | `~/.local/share/workstation-suite/` | `XDG_DATA_HOME` |
| CLI launcher | `~/.local/bin/ws` | — |
| Shell hook (installed) | `~/.config/workstation-suite/ws.zsh` | — |
| Journal reports | `~/Documents/journal/YYYY-MM-DD.md` | — |
| Screenshots | `~/Pictures/Screenshots/ws-*.png` | — |
| Whisper model | `~/.local/share/whisper.cpp/models/ggml-*.bin` | — |

`ws paths` prints the three main roots in machine-readable form.

### 5.2 Config files

| File | Owner | Fields |
|---|---|---|
| `guardian.json` | Guardian | `interval`, `allow_ports`, `allow_processes`, `expected_vpn`, `failed_auth_threshold`, `max_events_in_panel` |
| `ai.json` | AI | `model`, `url`, `keep_alive` |
| `voice.json` | Voice | `duration`, `model`, `stt_command`, `whisper_model`, `speak_replies` |
| `workspaces.json` | Workspaces | `names`, `rules`, `show_panel_label` |
| `honey.json` | Honey | `decoys`, `canary_dir`, `threshold`, `window` |

All JSON is written atomically (temp file + rename). Missing keys fall back to defaults.

### 5.3 State files

| File | Meaning |
|---|---|
| `ws.db` | SQLite database (all history) |
| `guardian-baseline.json` | last observed Guardian state (diff base) |
| `guardian-trusted.json` | wildcard listeners accepted as normal |
| `guardian-status.json` | what the panel reads every 5s |
| `journal/YYYY-MM-DD.tsv` | raw zsh command log |
| `journal/extra-YYYY-MM-DD.jsonl` | notes, screenshots, voice commands |
| `last_command.tsv` | last real command, used by `fix`/`explain` |
| `netrec-notify.json` | notification rate-limit timestamp |
| `voice/*.wav` | temporary recordings (deleted after transcription) |
| `ollama.log` | output of on-demand `ollama serve` |
| `guardian.lock`, `netrec.lock`, `honey.lock` | single-instance locks |

### 5.4 Data files

| Path | Meaning |
|---|---|
| `data/reports/` | Guardian, Rot, and machine journal reports |
| `data/timemachine/<sha1>/` | one bare shadow-git repo per snapshotted directory |
| `data/honey/` | four decoy credential files |
| `data/canary/` | forty canary documents |

### 5.5 Database tables

`ws.db` uses WAL mode and foreign keys are not needed (single user).

| Table | Columns | Written by |
|---|---|---|
| `guardian_snapshots` | `ts, level, score, state` | Guardian every check |
| `guardian_events` | `ts, severity, kind, message, data, acknowledged` | Guardian on changes |
| `tm_events` | `ts, cwd, command, reason, snapshot, status` | Time Machine |
| `journal_extra` | `ts, kind, text, path` | Journal notes/screenshots/voice |
| `net_intervals` | `proto, local, peer, process, pid, start_ts, last_ts, end_ts, bytes_sent, bytes_recv, start_sent, start_recv` | Net recorder |
| `net_seen` | `peer, process, first_ts, last_ts, count` | First-seen endpoint tracking |
| `net_events` | `ts, kind, message, peer, process, pid` | New outbound endpoints |
| `net_dns` | `ts, query` | Reserved (schema present) |
| `honey_events` | `ts, decoy, action, detail, severity` | Honey daemon |
| `ai_log` | `ts, mode, prompt, response` | AI helpers |

### 5.6 Retention

`ws prune` (also run by the Guardian and Netrec daemons every 6 hours) deletes:

| Table | Kept |
|---|---|
| `guardian_snapshots` | 14 days |
| `guardian_events` | 90 days |
| `tm_events` | 365 days |
| `net_intervals` | 30 days after the connection closed |
| `net_seen` | 90 days since last seen |
| `net_events` | 90 days |
| `net_dns` | 30 days |
| `honey_events` | 180 days |
| `ai_log` | 180 days |
| `journal_extra` | 730 days |

Shadow-git snapshot repositories are **not** auto-deleted; remove
`data/timemachine/<hash>/` manually if you need space. The corresponding `tm_events` row must
be kept if you want `ws tm show/restore` to work.

---

## 6. Shared CLI commands

### 6.1 `ws status`

One-screen dashboard plus a machine-readable mode.

```bash
ws status
ws status --json
```

Text shows Guardian score/level/summary, firewall, VPN, failed-auth, network intervals and
freshness, honey events (24h), Time Machine snapshots (24h), journaled commands today, and
service states.

`--json` shape:

```json
{
  "guardian": {"score": 100, "level": "green", "summary": "no changes",
               "ts": 0, "failed_auth": -1, "firewall": "running", "vpn": []},
  "netrec": {"intervals": 0, "active": 0, "last_sample": 0},
  "honey": {"events_24h": 0},
  "timemachine": {"snapshots_24h": 0},
  "journal": {"commands_today": 0},
  "services": {"workstation-guardian.service": "active", "...": "active"}
}
```

### 6.2 `ws init`

Creates directories and default config, captures a Guardian baseline, plants honeytokens,
writes workspace defaults, and takes one network sample.

```bash
ws init
```

**Important:** `ws init` (and therefore `bash install.sh`) re-baselines Guardian and **trusts
all wildcard listeners currently present**. Re-run it only when you mean to accept the current
state, or use `ws guardian trust` for a targeted acceptance.

### 6.3 `ws config`

Prints the config directory and whether each config file exists, plus the state/data layout.

```bash
ws config
```

### 6.4 `ws paths`

Machine-readable paths, one per line, tab-separated:

```bash
ws paths
# config	/home/you/.config/workstation-suite
# state	/home/you/.local/state/workstation-suite
# data	/home/you/.local/share/workstation-suite
```

### 6.5 `ws prune`

Deletes old rows according to the retention table.

```bash
ws prune
# pruned 1234 old row(s)
```

### 6.6 `ws manual`

Opens this file in `less` (or prints the path if no pager).

```bash
ws manual
ws manual --print     # cat the whole manual
ws manual --path      # just print the file path
```

### 6.7 `ws --version` / `ws --help`

```bash
ws --version
ws --help
ws <tool> --help
```

### 6.8 Internal functions (`wscli/util.py`)

| Function | Purpose |
|---|---|
| `ensure_dirs()` | create state/data/config plus `reports`, `timemachine`, `journal` |
| `clock(ts)` | local `YYYY-MM-DD HH:MM:SS` |
| `now()` | epoch seconds |
| `today()` | local `YYYY-MM-DD` |
| `load_json(path, default)` | read JSON, return default on missing/invalid |
| `save_json(path, obj)` | atomic write (temp + `os.replace`) |
| `run(args, timeout, input_text, check, env, shell, cwd)` | subprocess wrapper; returns rc 124 on timeout, 127 on OSError instead of raising |
| `which(name)` | `shutil.which` |
| `notify(title, body, urgency)` | `notify-send` desktop notification |
| `human_bytes(n)` | `B`/`KB`/`MB`/`GB` formatting |
| `sha1(text)` | hex SHA-1 of a string |
| `file_sha1(path)` | hex SHA-1 of a file, `""` on error |
| `log(msg)` | timestamped line to stdout (captured by journalctl) |
| `Lock(name)` | flock-based single-instance guard |
| `Lock.acquire()` | non-blocking exclusive lock; writes PID; false if held |
| `Lock.release()` | unlock and close |
| `is_private_ip(ip)` | loopback/private/link-local check |
| `split_hostport(text)` | split `host:port`, `[v6]:port`, `*:*` |
| `parse_ss(line)` | parse one `ss` row into proto/state/local/peer/process/pid |
| `ss_connections()` | run `ss -H -tunap`, return parsed non-empty rows |
| `ss_listeners()` | run `ss -H -tulpn`, return listening rows |
| `read_text(path)` | tolerant UTF-8 read |
| `confirm(prompt, default)` | terminal `[y/N]` or `[Y/n]` |
| `open_path(path)` | `xdg-open` a file/directory |
| `temp_file(prefix, suffix)` | unique temp path under the state directory |

### 6.9 Internal functions (`wscli/db.py`)

| Function | Purpose |
|---|---|
| `conn()` | lazy SQLite singleton, applies schema, WAL mode |
| `q(sql, params)` | SELECT returning rows |
| `x(sql, params)` | execute/write, commit, return `lastrowid` |
| `j(obj)` | JSON-serialize for TEXT columns |
| `now()` | epoch seconds |
| `prune(now_ts)` | apply the retention table, count removed rows |

### 6.10 Internal functions (`wscli/main.py`)

| Function | Purpose |
|---|---|
| `cmd_init(args)` | create configs, guardian baseline, honeytokens, workspaces, first net sample |
| `_services()` | map the three units to `is-active` state |
| `cmd_status(args)` | text/JSON dashboard |
| `cmd_config(args)` | print config files and locations |
| `cmd_paths(args)` | tab-separated config/state/data roots |
| `cmd_prune(args)` | call `db.prune()` and report count |
| `cmd_manual(args)` | print/page `MANUAL.md` (`--print`, `--path`) |
| `build_parser()` | define every subcommand and option |
| `main(argv)` | parse, dispatch, handle Ctrl-C/broken pipe/errors |

---

## 7. Guardian — personal SOC

### 7.1 What it does

Guardian captures a **baseline** of security-relevant machine state, then diffs against it on
every check. It produces:

- a **posture score** (0–100) and level (`green` / `amber` / `red`);
- an event stream of changes (new listeners, DNS/route/USB/autostart/authorized_keys/VPN/auth);
- a list of **unexpected wildcard listeners**;
- a status JSON for the GNOME panel;
- Markdown/HTML reports and a panic mode.

Checks performed (`collect_state`):

| Area | Source | Alert on |
|---|---|---|
| Listening sockets | `ss -H -tulpn` | new listener; wildcard listener not trusted |
| DNS servers | `resolvectl status`, fallback `/etc/resolv.conf` | any change |
| Default route | `ip route show default` | any change |
| USB devices | `lsusb` | any change |
| VPN interfaces | `ip -o link show` (`tun`, `tap`, `wg`, `tailscale`, `zt`, `ppp`, `proton`) | up/down, missing when expected |
| Autostart | `~/.config/autostart/*.desktop` and `~/.config/systemd/user/*.service` | mtime/hash change |
| SSH keys | SHA-1 of `~/.ssh/authorized_keys` (contents never stored) | any change (critical) |
| Firewall | `firewall-cmd --state` or `ufw status` | posture display |
| Failed auth | `journalctl` last hour, patterns `Failed password`, `authentication failure`, `FAILED SU`, `pam_unix.*failure` | count ≥ threshold |

### 7.2 Scoring

```
score = 100
      - 20 × number of unexpected wildcard listeners
      - 30 × number of critical change events
      - 10 × number of warning change events
clamp(score, 0, 100)

level = red    if any critical event or unexpected wildcard listener
        amber  if any warning event
        green  otherwise
```

Loopback listeners (`127.0.0.1`, `::1`) are always low risk. Processes in `allow_processes`
and ports in `allow_ports` are ignored.

### 7.3 Trusted wildcard listeners

A wildcard bind (`0.0.0.0`, `::`, `*`) is not automatically bad — nginx on `:80` and
systemd-resolved on `:5355` are normal. At `ws init` (or the first daemon start, when no baseline exists), all wildcard binds
present are written to `guardian-trusted.json` keyed by `proto/address` (not process, because
unprivileged users often cannot read the process name). After that, **only new wildcard
binds are flagged**. Restarting the service preserves the baseline and trust set, so a
listener that appeared while Guardian was stopped still shows up as a change. Accept a
deliberate new one with:

```bash
ws guardian trust
```

### 7.4 Commands

| Command | What it does |
|---|---|
| `ws guardian init` | capture baseline, trust current wildcard binds, evaluate |
| `ws guardian status` | print last status (evaluates if no status exists) |
| `ws guardian check` | run one check now, persist and print |
| `ws guardian daemon` | foreground monitor loop (systemd runs this) |
| `ws guardian events [--limit N]` | recent events from SQLite |
| `ws guardian allow <port\|process>` | add to allow list |
| `ws guardian trust` | trust all current wildcard binds |
| `ws guardian report [--html] [--open]` | write report to `data/reports/` |
| `ws guardian panic [--strict]` | lock session, mute mic, clear clipboard, hide banners |
| `ws guardian normal` | unmute mic, restore banners, optionally firewall panic off |

### 7.5 Walkthroughs

```bash
# See posture
ws guardian status

# Something new is listening on 0.0.0.0:8080
ws guardian allow 8080          # by port
ws guardian allow node          # or by process
ws guardian trust               # or trust all current wildcard binds

# Investigate history
ws guardian events --limit 50
ws guardian report --html --open

# Panic button (immediate)
ws guardian panic
# Recover
ws guardian normal
ws guardian normal               # asks before disabling firewall panic mode
```

`panic --strict` additionally asks for confirmation, then runs
`sudo firewall-cmd --panic-on` (all networking drops). `normal` asks before
`firewall-cmd --panic-off`.

### 7.6 Config (`~/.config/workstation-suite/guardian.json`)

```json
{
  "interval": 30,
  "allow_ports": [],
  "allow_processes": ["systemd-resolved", "avahi-daemon", "cupsd", "sshd",
                       "dhclient", "NetworkManager", "pipewire", "wireplumber",
                       "gnome-shell"],
  "expected_vpn": false,
  "failed_auth_threshold": 10,
  "max_events_in_panel": 8
}
```

- `interval` — daemon check period in seconds (minimum enforced 5).
- `allow_ports` — port numbers treated as expected.
- `allow_processes` — process names treated as expected.
- `expected_vpn` — when true, absence of a VPN interface is a critical event.
- `failed_auth_threshold` — failed-auth count that becomes critical.
- `max_events_in_panel` — reserved; the current panel shows the last 4 events and the status
  file carries the last 12.

### 7.7 Data

| Path | Contents |
|---|---|
| `state/guardian-baseline.json` | diff base |
| `state/guardian-trusted.json` | accepted wildcard binds |
| `state/guardian-status.json` | panel contract |
| DB `guardian_events`, `guardian_snapshots` | history |
| `data/reports/guardian-*.md/.html` | reports |

### 7.8 Internal functions (`wscli/guardian.py`)

| Function | Purpose |
|---|---|
| `load_config()` | merge defaults with `guardian.json` |
| `save_config(cfg)` | atomically write config |
| `_dns_servers()` | parse `resolvectl status` (fallback `/etc/resolv.conf`), skip IPv6 tokens |
| `_autostart()` | hash autostart `.desktop` files and user unit files |
| `collect_state()` | build the full state snapshot (listeners, route, DNS, USB, VPN, autostart, key hash, firewall, failed auth) |
| `_listener_key(item)` | `proto/local/process` identity for diffing |
| `_bind_key(item)` | `proto/local` identity for trust |
| `load_trusted()` / `save_trusted()` | read/write the trusted bind set |
| `trust_current()` | add every current non-allowed wildcard bind to the trusted set |
| `_port_allowed(item, cfg)` | true if process allowed, port allowed, or loopback |
| `_wildcard(item)` | true if bound to `0.0.0.0`, `::`, or `*` |
| `diff_state(prev, cur, cfg)` | emit listener/VPN/auth/config change events |
| `risky_listeners(cur, cfg)` | wildcard binds that are neither allowed nor trusted |
| `evaluate(write=True)` | collect, diff, score, persist status/snapshot/events, update baseline |
| `init()` | baseline + trust current + evaluate |
| `print_status(status=None)` | terminal rendering |
| `daemon()` | lock, capture a baseline only if none exists, check loop, prune every 6h, SIGTERM handling |
| `allow(target)` | add port or process to config |
| `report(html_mode, open_after)` | write Markdown/HTML report with last 300 events |
| `panic(strict)` | lock session, mute source, clear clipboard, disable banners, optional firewall panic |
| `normal()` | reverse mic/banner changes, optional firewall panic off |
| `events(limit)` | print recent events |
| `cmd(args)` / `build_parser(sub)` | CLI dispatch and argument definitions |

### 7.9 Limits and safety

- Failed-auth counting depends on journal contents; systems without auth failures report `-1`
  (`n/a`), not zero.
- Process names for other users' sockets may be unreadable; wildcard severity is then
  `critical` if no process is known.
- Panic locks the session immediately without confirmation — that is the point of a panic
  button. The mic stays muted until `ws guardian normal`.
- `firewall-cmd --panic-on` blocks networking, including SSH; use a local console.

---

## 8. Guardian Panel — GNOME extension

### 8.1 What it does

Adds a shield to the top bar showing `🛡 <score>` in green, amber, or red. Clicking opens:

- level, score, summary;
- firewall, VPN, listener count;
- the last four events;
- up to three risky wildcard listeners;
- actions: **Run check now**, **Open full report**, **Panic mode**, **Show dashboard**.

The extension reads `~/.local/state/workstation-suite/guardian-status.json` every 5 seconds;
it does not need D-Bus. If the file is missing it shows `🛡 ?` and offers initialization.

### 8.2 How it starts

Enabled in `org.gnome.shell enabled-extensions`. GNOME loads it at login (Wayland). Check
state after login with:

```bash
gnome-extensions info guardian@chiragk
gnome-extensions list --enabled
```

### 8.3 Actions

The menu spawns `~/.local/bin/ws` with:

| Menu item | Command |
|---|---|
| Run check now | `ws guardian check` |
| Open full report | `ws guardian report --html --open` |
| Panic mode | `ws guardian panic` |
| Show dashboard | `ws status` |

### 8.4 Internal functions (`gnome-extensions/guardian@chiragk/extension.js`)

| Function | Purpose |
|---|---|
| `readStatus()` | read and JSON-parse the status file |
| `enable()` | create indicator, add to top bar, start 5s timer |
| `disable()` | remove timer and indicator |
| `_refresh(force)` | re-render only when the status JSON changed |
| `_truncate(text, max)` | shorten long event text |
| `_disabled(text)` | add insensitive menu row |
| `_separator()` | add separator |
| `_action(text, args)` | add clickable row that spawns `ws` |
| `_run(args)` | spawn `ws` asynchronously |

### 8.5 Troubleshooting

Panel missing = extension not loaded. Log out/in once. If it still fails:

```bash
journalctl -f -o cat /usr/bin/gnome-shell     # may need sudo on some setups
```

No score = Guardian has not written a status yet:

```bash
ws guardian init
systemctl --user restart workstation-guardian
```

---

## 9. Network Flight Recorder

### 9.1 What it does

Every 5 seconds it snapshots active sockets from `ss`, stores one **interval row per socket
identity** (protocol + local address + peer + PID), and updates per-socket byte counters. When
a socket disappears, the row gets an `end_ts`. This answers questions that live tools cannot:

- What was this machine talking to at 02:14 last night?
- Which process opened a connection to that IP?
- Which endpoint transferred the most data in the last hour?
- Have I ever seen this peer before?

### 9.2 Dev and security value

- **Dev:** debug background updaters, package managers, IDE telemetry, container pulls, and
  "why is my network slow?" with per-peer byte totals.
- **Security:** spot unexpected outbound endpoints and beaconing; correlate a process with a
  destination; keep history after the connection closes.

### 9.3 How it starts

`workstation-netrec.service` runs `ws netlog daemon` (5-second loop, flock-protected). Data
lands in `net_intervals`. The daemon prunes old rows at startup and every 6 hours.

### 9.4 Commands

| Command | What it does |
|---|---|
| `ws netlog status` | interval count, active count, freshness warning |
| `ws netlog sample` | take one sample now (JSON result) |
| `ws netlog daemon` | foreground loop (systemd) |
| `ws netlog around <time> [--window N]` | sockets active around a time; N minutes each side (default 5) |
| `ws netlog new [--hours N]` | endpoints first seen in the last N hours (default 24) |
| `ws netlog top [--minutes N]` | top 25 process/peer pairs by bytes (default 60) |
| `ws netlog events [--limit N]` | new-endpoint events |
| `ws netlog top --minutes 10` | short-window traffic check |

`around` accepts `HH:MM`, `HH:MM:SS`, `YYYY-MM-DD HH:MM[:SS]`, or `now`.

### 9.5 Walkthroughs

```bash
# What was happening around 02:14?
ws netlog around 02:14 --window 10

# What talked the most in the last 30 minutes?
ws netlog top --minutes 30

# Which endpoints are new since yesterday?
ws netlog new --hours 24

# Recent new-endpoint alerts
ws netlog events
```

### 9.6 What is filtered and what is recorded

- **Recorded:** TCP established and connected UDP sockets with a real peer.
- **Skipped:** `LISTEN` sockets, unconnected UDP, wildcard peers (`*`, `0.0.0.0`, `::`), and
  entries with no numeric peer port.
- **Loopback is recorded** (useful for local service debugging) but never triggers alerts.
- **New-endpoint notification** only for a first-seen external peer, `ESTAB`, and a process not
  in `ALLOW_PROCESSES` (`systemd-resolved`, `dnf`, `packagekitd`, `chrome`, `firefox`).
  Notifications are rate-limited to one per 30 seconds.

### 9.7 Config

No user config file. Constants at the top of `wscli/netrec.py`:

```python
ALLOW_PROCESSES = {"systemd-resolved", "dnf", "packagekitd", "chrome", "firefox"}
```

Edit and restart the service to change notification filtering.

### 9.8 Data

| Table | Contents |
|---|---|
| `net_intervals` | one row per socket lifetime, with counters and end time |
| `net_seen` | first/last time and count per peer+process |
| `net_events` | new outbound endpoint events |

Byte values come from kernel counters in `ss -tinp` (`bytes_sent` / `bytes_received`). For
sockets that disappear between samples, the last known value is kept. `top` and `around`
compute deltas from the counters captured when the interval opened.

### 9.9 Internal functions (`wscli/netrec.py`)

| Function | Purpose |
|---|---|
| `ss_bytes()` | parse `ss -H -tinp` into `(local, peer) → (sent, recv)` |
| `_key(proto, local, peer, pid)` | stable identity for an open socket |
| `_notify_new(peer, process, pid)` | rate-limited desktop notification for a new peer |
| `sample()` | sync intervals with current sockets, record new peers/events, close disappeared ones |
| `daemon()` | 5s loop, lock, startup/periodic prune, signal handling |
| `_parse_time(value)` | parse `around` time formats |
| `around(when, window_min)` | print intervals overlapping the time window |
| `new_endpoints(hours)` | print peers first seen since a cutoff |
| `top(since)` | aggregate bytes by process+peer for a window |
| `events(limit)` | print new-endpoint events |
| `status()` | counts, last sample, stale warning |
| `cmd(args)` / `build_parser(sub)` | CLI dispatch and arguments |

### 9.10 Limits

- `ss` counters are per socket; very short connections may appear with zero bytes.
- Process names are only available for your own processes; other sockets show `?`.
- Data is sampled, not captured — a connection shorter than 5 seconds can be missed.
- Retention is 30 days after close; archive the DB if you need longer.

---

## 10. Honeytoken Tripwire

### 10.1 What it does

Plants fake credentials and canary files, then watches them with `inotifywait`. Decoy access is
recorded; canary activity is counted, and canary deletion/move or mass modification raises
critical alerts.

Planted by `ws honey init`:

| File | Looks like |
|---|---|
| `data/honey/credentials` | fake AWS access key/secret |
| `data/honey/prod.env` | fake environment with DB password/API key |
| `data/honey/passwords.txt` | fake password list |
| `data/honey/id_rsa` | fake SSH private key |
| `data/canary/invoice-2026-01.txt` … `-40.txt` | 40 canary documents |

With `--home`, also writes `~/Projects/.env.decoy`, `~/.aws/credentials.decoy`, and
`~/.ssh/id_rsa.decoy` if those directories exist.

### 10.2 Dev and security value

- **Security:** catches credential scanners, ransomware encrypting files, and anyone poking at
  files that should never be read.
- **Dev:** a zero-dependency tripwire around secrets; useful in demos and incident drills.
- The decoys are 0600 and contain only fake data.

### 10.3 How it starts

`workstation-honey.service` runs `ws honey daemon`. On startup it initializes decoys if
missing, takes a flock, then runs:

```bash
inotifywait -m -r -e access,modify,attrib,delete,move,create,open --format '%w%f|%e' <paths>
```

Watched paths are the decoy files, the canary directory, and `data/honey/` (directory watches
cover their children, duplicates are removed). The daemon restarts `inotifywait` if it dies.

### 10.4 Alert rules

| Condition | Severity | Notification |
|---|---|---|
| Decoy file opened/touched | warning | "Honeytoken touched" (rate-limited 2s) |
| Canary deleted or moved | critical | "Honeytoken canary deleted" (rate-limited 5s) |
| ≥ threshold canary events within window | critical | "possible ransomware" |
| Open/modify/create on canaries | counted toward the ransomware threshold | stored only when the threshold fires |

Defaults: `threshold = 10`, `window = 10` seconds.

### 10.5 Commands

| Command | What it does |
|---|---|
| `ws honey init [--force] [--home]` | create decoys/canaries; `--force` overwrites, `--home` adds home decoys |
| `ws honey daemon` | foreground watcher (systemd) |
| `ws honey test` | open the first decoy to verify alerts |
| `ws honey events [--limit N]` | recent honey events |
| `ws honey status` | decoy count, canary dir, events in 24h |

### 10.6 Walkthrough

```bash
ws honey init
ws honey test
ws honey events
ws honey status
```

Expected event after `test`:

```
2026-12-11 01:38:22  warning   .../honey/credentials  (OPEN)  decoy file touched (pid unavailable without auditd)
```

### 10.7 Config (`~/.config/workstation-suite/honey.json`)

```json
{
  "decoys": ["/home/you/.../honey/credentials", "..."],
  "canary_dir": "/home/you/.local/share/workstation-suite/canary",
  "threshold": 10,
  "window": 10
}
```

Edit `threshold`/`window` to tune the ransomware heuristic. Run `ws honey init --force` to
regenerate content (it keeps the config list).

### 10.8 Data

| Path | Contents |
|---|---|
| `data/honey/` | decoy files |
| `data/canary/` | 40 canary files |
| `config/honey.json` | paths and thresholds |
| DB `honey_events` | all events |

### 10.9 Internal functions (`wscli/honey.py`)

| Function | Purpose |
|---|---|
| `config()` | defaults + `honey.json` |
| `init(force, include_home)` | write decoy/canary files, chmod 600, update config |
| `_watch_paths(cfg)` | deduplicate existing decoy/canary/honey paths |
| `_handle(path, action, cfg, state)` | classify canary vs decoy, apply alert rules, insert event, notify |
| `daemon()` | require `inotifywait`, init if needed, lock, run/restart watcher, SIGTERM |
| `test()` | read the first decoy to trigger an event |
| `events(limit)` | print recent events |
| `status()` | decoy count and 24h event count |
| `cmd(args)` / `build_parser(sub)` | CLI dispatch and arguments |

### 10.10 Limits

- Without `auditd`, the PID of the accessing process is unavailable; the event records the
  path and action only.
- Inotify does not see remote NFS/SMB access, only local filesystem events.
- An attacker with root can read the files without triggering anything if they also stop the
  service; this is a tripwire, not a rootkit detector.
- Fake credentials are fake. Never use them anywhere.

Uninstall cleanup note: home decoys created with `--home` are listed in `honey.json`; remove
them manually if you used that option (`uninstall.sh` does not delete arbitrary home files).

---

## 11. Context Workspaces

### 11.1 What it does

Gives each GNOME workspace a name, shows the active name in the top bar, and automatically
moves new windows to the workspace that matches a regex rule.

Default names: `Comms`, `Code`, `Web`, `Security`, `Media`, `Scratch`.

Default rules (first match wins):

| Workspace | Class regex | Title regex |
|---|---|---|
| 1 Comms | `slack\|discord\|telegram\|signal\|thunderbird` | — |
| 2 Code | `code\|zed\|cursor\|jetbrains\|idea\|pycharm\|webstorm` | — |
| 2 Code | `firefox\|chromium\|chrome\|epiphany` | `github\|gitlab\|stackoverflow\|localhost\|127\.0\.0\.1` |
| 3 Web | `firefox\|chromium\|chrome\|epiphany` | — |
| 4 Security | `wireshark\|virt-manager\|burpsuite\|nmap\|org\.gnome\.nmap\|gnome-nettool` | — |
| 5 Media | `spotify\|vlc\|mpv\|totem\|rhythmbox` | — |
| 6 Scratch | `org\.gnome\.terminal\|org\.gnome\.ptyxis\|ptyxis\|kgx\|console\|kitty\|alacritty\|foot\|wezterm\|terminator\|tilix` | — |

### 11.2 How it starts

- **Extension:** enabled in GNOME settings; loaded at login; reads `workspaces.json` every 5s;
  routes windows on `window-created` (retries at 400ms and 1600ms because class/title can
  arrive late); exports D-Bus at `/org/chiragk/Workspaces`.
- **CLI:** reads/writes the same JSON; `go`/`apply` call the extension over D-Bus.

### 11.3 Commands

| Command | What it does |
|---|---|
| `ws workspace list` | show names, active workspace marker, and rules |
| `ws workspace init [--force]` | write default config |
| `ws workspace name <index> <name...>` | rename workspace and reload extension |
| `ws workspace go <index>` | switch to workspace (needs extension) |
| `ws workspace apply` | move all existing windows according to rules |
| `ws workspace status` | is the D-Bus extension reachable? |
| `ws ctx ...` | alias for `ws workspace ...` |

### 11.4 Walkthrough

```bash
ws workspace list
ws workspace name 2 "Backend"
ws workspace go 2
ws workspace apply
```

After editing `workspaces.json` by hand, the extension reloads within 5 seconds; `ws workspace
name` also triggers an immediate reload.

### 11.5 Config (`~/.config/workstation-suite/workspaces.json`)

```json
{
  "names": {"1": "Comms", "2": "Code", "3": "Web", "4": "Security",
            "5": "Media", "6": "Scratch"},
  "rules": [
    {"class": "slack|discord", "title": "", "workspace": 1},
    {"class": "code|zed", "title": "", "workspace": 2},
    {"class": "firefox", "title": "github|localhost", "workspace": 2},
    {"class": "firefox", "title": "", "workspace": 3}
  ],
  "show_panel_label": true
}
```

- `class` / `title` are case-insensitive regular expressions. Empty means "don't care".
- `workspace` is 1-based and must exist (GNOME dynamic workspaces create them as needed).
- Rules are evaluated top to bottom; the first match wins.
- `show_panel_label: false` shows `▣ <number>` instead of the name.
- Invalid regex falls back to substring matching.
- Sticky windows, transient dialogs, and non-normal window types are never moved.

### 11.6 D-Bus API

Bus: session · destination `org.gnome.Shell` · path `/org/chiragk/Workspaces` ·
interface `org.chiragk.Workspaces`.

| Method | Input | Output | Meaning |
|---|---|---|---|
| `Activate` | `u` index (0-based) | `s` | switch workspace |
| `ApplyRules` | — | `s` `moved N window(s)` | route existing windows |
| `Reload` | — | `s` `ok` | re-read config |
| `Status` | — | `s` active index + 1 | current workspace |
| `List` | — | `s` JSON names | configured names |

Raw call:

```bash
gdbus call --session --dest org.gnome.Shell \
  --object-path /org/chiragk/Workspaces \
  --method org.chiragk.Workspaces.Status
```

### 11.7 Internal functions (`wscli/workspaces.py`)

| Function | Purpose |
|---|---|
| `ensure_config(force)` | create defaults if missing or `force` |
| `load()` | defaults + JSON, normalized names to strings |
| `save(cfg)` | atomic write |
| `_dbus(method, *args)` | call the extension; return `(ok, output/error)` |
| `_reload_extension()` | D-Bus `Reload` |
| `list_()` | print names/rules/active marker |
| `set_name(index, name)` | update name and reload extension |
| `go(index)` | D-Bus `Activate(index-1)` |
| `apply_rules()` | D-Bus `ApplyRules` |
| `status()` | D-Bus `Status` + config path |
| `cmd(args)` / `build_parser(sub)` | CLI dispatch and arguments |

Extension functions (`gnome-extensions/context-workspaces@chiragk/extension.js`):

| Function | Purpose |
|---|---|
| `enable()` | indicator, config load, signal handlers, D-Bus export, 5s poll |
| `disable()` | remove timers/signals/D-Bus/indicator |
| `Activate(index)` | switch workspace with bounds check |
| `ApplyRules()` | route all normal windows; returns count |
| `Reload()` / `Status()` / `List()` | D-Bus methods |
| `_loadConfig(force)` | parse JSON only when changed |
| `_buildMenu()` | workspace list and action items |
| `_updateLabel()` | panel label from active workspace |
| `_onWorkspaceChanged()` | update label/menu |
| `_tick()` | poll config and workspace count/index |
| `_onWindowCreated(win)` | schedule routing attempts |
| `_schedule(win, delayMs)` | delayed `_applyToWindow` |
| `_matches(rule, win)` | regex/substring class+title match |
| `_applyToWindow(win)` | skip special windows, find first rule, change workspace |

### 11.8 Limits

- Wayland may hide `WM_CLASS` for some apps; rules then fall back to title only.
- The panel follows the configured names, not GNOME's native workspace switcher labels.
- If the extension is not loaded, `go`/`apply` print a clear error; nothing is faked.

---

## 12. Auto Lab Journal

### 12.1 What it does

Records every interactive zsh command and turns the day into a Markdown lab notebook:

- raw TSV: epoch, exit code, duration, cwd, command;
- notes and screenshots in a JSONL sidecar;
- `ws journal report`: totals, failure count, terminal time, projects, AI summary, timeline,
  notes, and screenshots, saved to `~/Documents/journal/YYYY-MM-DD.md` and
  `data/reports/journal-YYYY-MM-DD.md`;
- `ws journal standup`: Yesterday / Today / Blockers.

### 12.2 Dev and security value

- **Dev:** never lose the command that fixed the build; generate a standup or a debugging
  timeline without taking notes.
- **Security:** local audit trail of what ran, where, and whether it failed. Commands prefixed
  with a space are intentionally **not** journaled (private commands).
- The journal contains command text; treat `~/.local/state` as sensitive. Nothing leaves the
  machine.

### 12.3 How it starts

The installed zsh hook runs:

- `preexec`: save command text/start time; if risky, snapshot the current directory first.
- `precmd`: write `journal/YYYY-MM-DD.tsv`; update `last_command.tsv` unless the command is a
  helper (`fix`, `explain`, `??`, `ws ai`, `ws voice`, `voice`, `rewind`, `oops`) so `fix` does
  not overwrite the failure it should diagnose.

No daemon is needed. Reports are generated on demand.

### 12.4 Commands

| Command | What it does |
|---|---|
| `ws journal timeline [--limit N] [--date YYYY-MM-DD]` | recent commands, newest last |
| `ws journal note <text...>` | append a note |
| `ws journal report [--date D] [--no-ai]` | build the Markdown report |
| `ws journal standup [--date D] [--no-ai]` | AI standup or a plain fallback |
| `ws journal shot [text...] [--ai]` | region screenshot logged to the journal; `--ai` prints OCR text |
| `ws shot [--ocr]` | standalone screenshot (not journaled) |

Shortcuts: `report`, `standup`, `shot` (standalone), `Super+Shift+J` (`ws journal shot`).

### 12.5 Walkthroughs

```bash
# What did I do today?
ws journal timeline --limit 30
ws journal report
ws journal report --no-ai          # no Ollama needed

# Add context while debugging
ws journal note "API 500 only after login; suspect token refresh"

# Capture a bug screenshot into today's report
ws journal shot "dashboard shows stale counts"

# Standup from yesterday's commands
ws journal standup
```

### 12.6 Report contents

```
# Lab Journal — 2026-12-11
- commands, failed, terminal time, projects

## Summary        <- local AI (optional)
## Timeline       <- last 300 commands as a table
## Notes
## Screenshots
```

`report` only asks the AI for a summary when commands exist and Ollama responds within 1s;
otherwise it silently skips the summary.

### 12.7 Data and format

`journal/YYYY-MM-DD.tsv` is tab-separated with five fields:

```
<epoch-seconds>\t<exit-code>\t<duration-seconds>\t<cwd>\t<command>
```

`journal/extra-YYYY-MM-DD.jsonl` lines:

```json
{"ts": 1796933123.33, "kind": "note", "text": "...", "path": ""}
```

`kind` is `note`, `screenshot`, `voice-command`, etc.

### 12.8 Internal functions (`wscli/journal.py`)

| Function | Purpose |
|---|---|
| `log_extra(kind, text, path)` | append one JSONL sidecar entry |
| `note(text)` | log a `note` and print confirmation |
| `commands_for(date)` | parse the TSV into dicts, tolerating bad lines |
| `extras_for(date)` | read the JSONL sidecar |
| `_md_escape(text)` | escape `\` and `|` for Markdown tables |
| `report(date, use_ai, standup)` | compute stats, optional AI summary, write both report copies |
| `_standup(commands, extras, use_ai)` | AI standup or plain fallback |
| `timeline(limit, date)` | print recent commands |
| `snap(text, use_ai)` | capture screenshot, log `screenshot`, optional OCR print |
| `cmd(args)` / `build_parser(sub)` | CLI dispatch and arguments |

### 12.9 Limits

- Only **interactive zsh** is journaled; bash, scripts, cron, and IDE terminals are not.
- Commands must start in a fresh terminal after installation to load the hook.
- Tab/newline characters in commands are flattened to spaces in the TSV.
- AI summaries send the last 300 command lines to localhost only; `--no-ai` disables that.
- Screenshots require a working portal or fallback backend.
- `--ai` OCR output is printed and is not embedded in the report; the report stores the
  screenshot link only.

---

## 13. JARVIS Shell — local AI

### 13.1 What it does

Four small helpers backed by local Ollama:

| Command | Purpose |
|---|---|
| `ws ai ask "question"` | Fedora-aware Q&A; command answers come in a bash block |
| `ws ai explain "command"` | explain one command in plain English |
| `ws ai fix [error] [--command C] [--cwd D] [--exit-code N]` | diagnose a failing command and propose a fix |
| `ws ai intent "text"` | JSON intent used by voice: `answer`, `run_command`, `open_project`, `note`, `none` |
| `ws ai status` | Ollama reachability, model, config path |

Shortcuts: `?? <question>` → `ws ai ask`; `fix` → `ws ai fix`; `explain [cmd]` → previous or
given command.

### 13.2 Dev value

- Works offline after the model is downloaded; no API keys or quotas.
- Prompts are Fedora/GNOME/Wayland-specific: `dnf` instead of `apt`, `firewall-cmd`,
  `systemctl`, Fedora paths.
- `fix` automatically uses the last command, exit code, and clipboard as error context.

### 13.3 How it starts

On demand. `ai.ensure_server()` checks `http://127.0.0.1:11434`; if down and `ollama` exists,
it spawns `ollama serve` detached, logging to `state/ollama.log`, and waits up to 15s. This
avoids a polkit prompt from the system service. `ws ai` works with either an already-running
Ollama or the on-demand process.

Model control:

```bash
ollama pull mistral
ollama list
ws ai status
```

### 13.4 Commands and options

```bash
ws ai ask "how do I free port 3000 on fedora"
ws ai explain "ss -tlnp 'sport = :8080'"
ws ai fix "ModuleNotFoundError: No module named requests" --command "python app.py" --exit-code 1
ws ai fix                       # uses last_command.tsv + clipboard
ws ai intent "open my api project"
ws ai status
```

`fix` argument handling: positional text is the error; `--command`, `--cwd`, `--exit-code`
override the values read from the last-command TSV.

### 13.5 Config (`~/.config/workstation-suite/ai.json`)

```json
{
  "model": "mistral",
  "url": "http://127.0.0.1:11434",
  "keep_alive": "30s"
}
```

- `model` — any model installed in Ollama.
- `url` — must stay local if you want the privacy guarantee.
- `keep_alive` — how long Ollama keeps the model in RAM.

Voice has its own `voice.json` with a `model` field; the intent router uses that config.

### 13.6 Data

Every request/response pair is logged to the `ai_log` table (`mode`, `prompt`, `response`)
for local debugging; retention 180 days. No network calls to anything except the configured
Ollama URL.

### 13.7 Internal functions (`wscli/ai.py`)

| Function | Purpose |
|---|---|
| `config()` | defaults + `ai.json` |
| `server_alive(timeout)` | GET `/api/tags` |
| `ensure_server(wait)` | spawn `ollama serve` in a new session if needed |
| `_request(prompt, system, model, ...)` | POST `/api/generate`, return text; log to `ai_log` |
| `generate(...)` | generic generation wrapper (plain or JSON mode) |
| `ask(question)` | Q&A with Fedora system prompt |
| `explain(command)` | command explanation prompt |
| `_last_command()` | read `last_command.tsv` + clipboard error context |
| `fix(error, command, cwd, exit_code)` | build a diagnosis prompt with context |
| `intent(text, model)` | strict-JSON router for voice; `model` overrides `ai.json` |
| `summarize(markdown, instruction)` | journal/standup summarizer |
| `cmd(args)` / `build_parser(sub)` | CLI dispatch and arguments |

### 13.8 Limits

- Small local models can be wrong; treat answers as suggestions. The voice intent prompt
  forbids inventing machine facts and prefers read-only commands, but still verify.
- First request after a cold start can take several seconds while the model loads.
- `ws ai` does not execute commands; only voice does, and only after confirmation.
- AI logs contain prompts; use `ws prune` or clear the table if prompts are sensitive.

---

## 14. Terminal Time Machine

### 14.1 What it does

Before a risky command, the zsh hook snapshots the current directory into a **separate bare
git repo** under `~/.local/share/workstation-suite/timemachine/<sha1-of-cwd>/`. It never
creates a `.git` in your project, never touches your real repository, and needs no root or
btrfs.

Risky patterns (regex in `wscli/timemachine.py`): `rm -r/-rf`, `rm ... *`, `dd ... of=`,
`mkfs`, `shred`, `truncate -s 0`, `git reset --hard`, `git clean -fd`, force-push,
`DROP TABLE/DATABASE`, `chmod -R 777`. Prefixed with a command separator (`;`, `|`, `&&`)
also counts.

```bash
ws tm check --command "rm -rf build"   # risky
ws tm check --command "ls -la"         # safe
```

### 14.2 Dev value

- Undo a bad `rm -rf`, a bad formatter run, or a destructive script.
- No snapshot daemon, no disk-wide snapshots: only the directory you are about to damage.
- Recover one file or every changed file from a specific moment.

### 14.3 How it starts

The hook runs synchronously before the risky command, so the snapshot exists before damage:

```
🔒 time machine: snapshotting ~/Projects/api before risky command…
```

Snapshot rules:

- refuse `$HOME` and `/`;
- the zsh hook only auto-snapshots under `$HOME`, `/tmp`, `/var/tmp`, `/mnt`, `/media`,
  `/run/media`; a manual `ws tm snapshot` can target any other directory except those two;
- refuse directories with more than **4000** files after excluding `.git`, `node_modules`,
  `.venv`, `venv`, `env`, `__pycache__`, caches, `dist`, `build`, `target`, etc.;
- if nothing changed since the last snapshot, record the event as `no changes` and create no
  new commit.

### 14.4 Commands

| Command | What it does |
|---|---|
| `ws tm snapshot [--cwd D] [--command C] [--reason R]` | manual snapshot |
| `ws tm check --command C` | print `risky` or `safe` |
| `ws tm list [--cwd D] [--limit N]` | snapshots, newest first |
| `ws tm show <id>` | commit metadata and `git show --stat` |
| `ws tm restore <id> [paths...] [--all] [--yes]` | restore changed files from that snapshot |
| `ws tm oops [--cwd D] [--yes]` | restore from the newest snapshot for this directory |
| `ws tm status [--cwd D]` | snapshot count and latest for a directory |

Shortcuts: `rewind` = `ws tm list`; `oops` = `ws tm oops --cwd "$PWD"`.

### 14.5 Walkthroughs

```bash
# See snapshots taken before risky commands
ws tm list

# Inspect one
ws tm show 7

# Restore everything that differs
ws tm restore 7 --yes

# Restore just one path from that snapshot
ws tm restore 7 src/main.py --yes

# "Undo the last risky thing here"
oops
```

Output of `oops` lists exactly which files differ before asking for confirmation.

### 14.6 What restore does and does not do

- Restores **modified and deleted** files that existed in the snapshot, using
  `git checkout <snapshot> -- <paths>` in the worktree.
- **Does not delete** files created after the snapshot (they are untracked and not part of the
  diff). Delete those yourself if needed.
- Overwrites current contents of the selected files; `--yes` skips the prompt.
- The snapshot repo is kept until you delete it manually.

### 14.7 Config and exclusions

There is no JSON config. Edit `RISK_PATTERN`, `EXCLUDES`, `MAX_FILES`, or `_PRUNE` in
`wscli/timemachine.py`. `EXCLUDES` is written to each shadow repo's `info/exclude`, so large
dependency/build directories are not stored.

The snapshot repo location is:

```
data/timemachine/<first 16 hex chars of sha1(absolute cwd)>/
```

`ws tm list` reads the mapping from `tm_events`; do not delete rows for snapshots you want to
keep.

### 14.8 Internal functions (`wscli/timemachine.py`)

| Function | Purpose |
|---|---|
| `is_risky(command)` | regex check used by the shell hook and voice |
| `_git_env(repo, worktree)` | environment isolating the shadow repo and worktree |
| `_repo_for(cwd)` | hash-based shadow repo path |
| `_count_files(worktree)` | count files with pruned dirs, early exit over the limit |
| `_ensure_repo(repo)` | create bare repo; migrate a legacy non-bare repo |
| `snapshot(cwd, command, reason)` | safety checks, `git add -A`, commit only on change, record event |
| `list_events(cwd, limit)` | print snapshot rows |
| `_event(id)` | fetch one row |
| `show(id)` | print commit metadata/stat |
| `restore(id, paths, all_files, assume_yes)` | diff, confirm, checkout selected files |
| `oops(cwd, assume_yes)` | restore newest snapshot for the directory |
| `status(cwd)` | count/latest for the directory |
| `cmd(args)` / `build_parser(sub)` | CLI dispatch and arguments |

### 14.9 Limits

- Only triggered by the zsh hook for recognized risky patterns, or manually.
- Not a full backup: ignores excluded directories and files above the size/count limits.
- No history for files created after the snapshot (as explained above).
- The snapshot is synchronous; a very large project can pause the prompt briefly. The count
  limit keeps this bounded.

---

## 15. JARVIS Voice

### 15.1 What it does

Push-to-talk voice control, fully local:

```
microphone ──► pw-record/arecord (16 kHz mono WAV)
           ──► whisper.cpp (local STT)
           ──► Ollama intent router (strict JSON)
           ──► confirmation dialog
           ──► command / project open / note / answer
```

Intents:

| Intent | Action |
|---|---|
| `run_command` | ask to run the exact command; risky ones require typing `RUN` |
| `open_project` | open a matching directory in VS Code/Zed/Cursor, else `xdg-open` |
| `note` | save to the journal sidecar |
| `answer` | display (and optionally speak) the reply |
| `none` | do nothing |

### 15.2 How it starts

On demand. The flow:

1. `record()` uses `pw-record` (PipeWire) for `duration` seconds; falls back to `arecord`.
2. `transcribe()` selects a backend:
   - custom `stt_command` with `{file}` (any CLI that prints text);
   - `whisper-cli` / `whisper-cpp` with a discovered `ggml-*.bin` model;
   - OpenAI `whisper` CLI if installed.
3. `handle()` calls `ai.intent()` and dispatches.
4. Confirmation uses zenity; `--no-ui` uses terminal prompts and no TTS.
5. Command output is shown in a text window and a notification; failures use critical urgency.

If STT is missing, `listen` offers a typed fallback so the intent/action pipeline still works.
If Ollama is down, `ai.ensure_server()` starts it on demand.

### 15.3 STT installation

The suite was verified with whisper.cpp built from source:

```bash
git clone https://github.com/ggml-org/whisper.cpp ~/Projects/whisper.cpp
cmake -S ~/Projects/whisper.cpp -B ~/Projects/whisper.cpp/build \
  -DCMAKE_BUILD_TYPE=Release -DWHISPER_BUILD_TESTS=OFF -DBUILD_SHARED_LIBS=OFF
cmake --build ~/Projects/whisper.cpp/build -j"$(nproc)"
cmake --install ~/Projects/whisper.cpp/build --prefix "$HOME/.local"

mkdir -p ~/.local/share/whisper.cpp/models
curl -L https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.en.bin \
  -o ~/.local/share/whisper.cpp/models/ggml-base.en.bin
```

Model search order: `voice.json` `whisper_model`, then
`~/.local/share/whisper.cpp/models`, `~/whisper.cpp/models`, `~/.cache/whisper`,
`/usr/share/whisper.cpp/models`; preferred names `base.en`, `base`, `small.en`, `small`,
`tiny.en`, `tiny`.

### 15.4 Commands

| Command | What it does |
|---|---|
| `ws voice listen [--seconds N] [--text "..."] [--no-ui] [words...]` | record/transcribe/act, or use supplied text |
| `ws voice say [--no-ui] <text...>` | send text through the intent router |
| `ws voice transcribe <file.wav>` | transcribe an audio file |
| `ws voice status` | backend, model, duration, Ollama, TTS |

Shortcut: `Super+Shift+V` → `ws voice listen`. The `voice` alias → `ws voice`.

### 15.5 Walkthroughs

```bash
# Check the pipeline
ws voice status

# Speak a request (6s recording)
ws voice listen

# Terminal-only, skip recording
ws voice listen --no-ui --text "run uname -r"

# Ask a machine question; the router turns it into a read-only command
ws voice listen --text "what is the current kernel version"

# Open a project
ws voice listen --text "open my api project"

# Save a note
ws voice listen --text "remember that the deploy key rotates on Friday"

# Test STT on an existing recording
ws voice transcribe ~/note.wav
```

Confirmed example from this machine:

```
🗣  what is the current kernel version
🤖 Checking.
Run this command?
uname -r [y/N] y
6.17.13-200.fc42.x86_64
```

### 15.6 Confirmation rules

- Safe command: zenity yes/no (or terminal `[y/N]` with `--no-ui`).
- **Risky command** (same detector as Time Machine): must type exactly `RUN`.
- With `--no-ui`, prompts are terminal-only and no speech is produced.
- Cancelled commands are logged as cancelled and nothing runs.

### 15.7 Config (`~/.config/workstation-suite/voice.json`)

```json
{
  "duration": 6,
  "model": "mistral",
  "stt_command": "",
  "whisper_model": "",
  "speak_replies": true
}
```

- `duration` — recording seconds.
- `model` — Ollama model for intent routing.
- `stt_command` — custom STT, e.g. `"my-stt {file}"`; empty means auto-detect.
- `whisper_model` — explicit path to a `ggml-*.bin`.
- `speak_replies` — use `spd-say` for replies.

### 15.8 Internal functions (`wscli/voice.py`)

| Function | Purpose |
|---|---|
| `config()` / `save_config()` | read/write voice config |
| `_zenity(args, timeout)` | run zenity if available |
| `_ask_text(prompt)` | zenity entry or terminal input (`NO_UI` aware) |
| `_ask_yes_no(prompt)` | zenity question or terminal confirm |
| `_show_text(title, text)` | print and optionally show a text-info window |
| `speak(text)` | `spd-say` reply |
| `_find_model()` | locate the best available whisper model |
| `stt_backend()` | detect custom/whisper.cpp/OpenAI/whisper-cli-missing-model |
| `_record_pw(path, duration)` | run `pw-record`, stop it after exactly `duration` seconds, verify file size |
| `record(seconds)` | `pw-record` then `arecord` fallback, clamped to 1–60s |
| `transcribe(path)` | run the selected backend and clean timestamps/output |
| `listen_once(seconds, typed)` | record/transcribe or typed fallback, then `handle` |
| `_clean_command(text)` | strip fences and language labels from model output |
| `_confirm_command(command)` | yes/no or `RUN` for risky commands |
| `_execute(command)` | confirm, log, run with `bash -lc`, show output, notify |
| `_open_project(target)` | fuzzy-match `~/Projects/*`, launch editor/open |
| `handle(text)` | route intent JSON to command/open/note/answer |
| `status()` | print backend/config/Ollama/TTS state |
| `cmd(args)` / `build_parser(sub)` | CLI dispatch and arguments |

### 15.9 Limits

- Speech recognition accuracy depends on the microphone and model; `base.en` is fast but not
  perfect.
- Voice records audio to a temporary WAV, then deletes it after transcription. If transcription
  crashes hard, a file may remain in `state/voice/`; delete it manually.
- The intent router is a small model; it can misclassify. Confirmation exists because of that.
- `run_command` executes with `bash -lc` in the shell's current directory, timeout 180s.
- TTS requires `spd-say`; `espeak-ng` alone is not used by the suite.
- `Super+Shift+V` requires the keybinding install and a GNOME session.

---

## 16. Rot Radar

### 16.1 What it does

Static analysis for code rot:

- unused Python functions/classes (AST);
- unused JS/TS functions/classes/arrow functions (regex);
- unused Python dependencies (`pyproject.toml`, `requirements*.txt`);
- unused JS dependencies (`package.json`);
- `.env*` keys defined but never referenced;
- feature flags referenced exactly once (likely orphaned).

### 16.2 Dev value

Find dead code before a refactor, remove dependencies that slow installs and widen supply-chain
risk, and spot stale feature flags. It is heuristic: findings are leads, not proof.

### 16.3 Commands

```bash
ws rot                         # scan current directory
ws rot --full                  # print every unused definition as well
ws rot --path ~/Projects/api   # scan another directory
```

The scan always writes a Markdown report to `data/reports/rot-<timestamp>.md` (including the
non-`--full` mode).

### 16.4 What is scanned

- Python `*.py`, JS/TS `*.js, .jsx, .ts, .tsx, .mjs, .cjs`.
- Skips `.git`, `node_modules`, `.venv`, `venv`, `dist`, `build`, `__pycache__`, and similar
  directories; files larger than 2 MB are ignored.
- Python definitions are top-level functions/classes; names starting with `__` and files under
  `tests/` or named `test_*` are excluded.
- A Python def is "unused" when its name appears **zero** times in the AST (definitions do not
  count as references).
- A JS def is "unused" when its name appears at most once in the file text and it is not
  `export`ed.
- Python dependency matching maps import names to package names for common cases
  (e.g. `yaml` → `pyyaml`, `PIL` → `pillow`).
- Env keys must match `[A-Z][A-Z0-9_]+`; references are `os.environ`, `os.getenv`, and
  `process.env`.
- A "flag" is an env key matching `FEATURE|ENABLE|FLAG|TOGGLE|EXPERIMENT` and referenced
  exactly once.

### 16.5 Walkthrough

```bash
cd ~/Projects/some-repo
ws rot
ws rot --full | less
```

Sample output:

```
Rot Radar — /home/you/Projects/api
  unused python defs: 2
  unused js defs:     0
  unused py deps:     1: requests
  ...
  dead: app/legacy.py:41 old_export
report: ~/.local/share/workstation-suite/reports/rot-20261211-013613.md
```

### 16.6 Internal functions (`wscli/rot.py`)

| Function | Purpose |
|---|---|
| `iter_files(root, exts)` | recursive file walk with skip dirs and 2 MB cap |
| `_rel(root, path)` | relative path for reports |
| `analyze_python(root, files)` | AST defs/refs/imports; inner `unused_defs` filters zero-reference names |
| `_declared_python_deps(root)` | parse `pyproject.toml` and requirements files |
| `_js_defs_and_refs(root, files)` | regex defs/refs/imports; export-aware unused list |
| `_declared_js_deps(root)` | dependencies/dev/peer from `package.json` |
| `env_vars(root)` | defined vs used env keys, orphan flags |
| `analyze(root)` | combine all analyses into one result dict |
| `_write_report(result)` | write Markdown report |
| `run_scan(root, full, save)` | run, print summary/`--full`, save report |
| `cmd(args)` / `build_parser(sub)` | CLI dispatch and arguments |

### 16.7 Limits

- Regex JS analysis can miss dynamic definitions and false-positive on same-name strings.
- Python refs are name-based, not scope-aware; a same-named local can mask a dead function.
- Dependencies imported only in tests or dynamically are reported as unused.
- Env vars read via `getattr(os.environ, ...)` or a config library may be missed.
- Never delete code solely because Rot Radar says so; verify with tests/type checks.

---

## 17. Self-Healing Devbox

### 17.1 What it does

A health scan for the workstation and current project, with a safe `--fix` mode and a
confirmation-gated port killer.

Checks:

- Python version (≥ 3.10).
- Config/state/data directories exist.
- Required tools: `ss`, `git`, `inotifywait`, `notify-send`, `journalctl`.
- Optional tools and hints: `tesseract`, `whisper-cli`, `wl-copy`, `docker`, `gjs`.
- Ollama reachable (or startable).
- User services installed/active; `systemctl --user --failed`.
- Honeytokens configured.
- Workspace config present.
- Shell hook sourced in `~/.zshrc`.
- Guardian status freshness (interval-aware).
- Network recorder freshness.
- Disk space for `$HOME` and `/var`.
- Common dev ports in use (3000, 3001, 4200, 5000, 5173, 8000, 8008, 8080, 8081, 8888, …).
- Project checks in the current directory:
  - `pyproject.toml` with missing/broken `.venv`;
  - `package.json` with missing `node_modules` or stale lockfile;
  - git merge/rebase in progress, detached HEAD, uncommitted changes;
  - broken symlinks (depth ≤ 4, limit 200).
- Number of commands journaled today.

### 17.2 Commands

| Command | What it does |
|---|---|
| `ws heal` | run all checks |
| `ws heal --fix` | also create dirs, start Ollama/services, initialize honeytokens/workspaces |
| `ws heal --json` | machine-readable results |
| `ws heal scan` | same as `ws heal` |
| `ws heal free-port <port> [--yes] [--force]` | SIGTERM the listener(s); `--force` uses SIGKILL |

`free-port` refuses PIDs 0/1 and the current process; it asks before acting unless `--yes`.
It never kills processes owned by other users (permission error is reported).

### 17.3 Walkthroughs

```bash
ws heal
ws heal --fix
ws heal free-port 3000
ws heal free-port 3000 --yes --force
```

The default scan exits non-zero only when a `FAIL`-level item exists; warnings/info do not
fail automation.

### 17.4 Internal functions (`wscli/heal.py`)

| Function | Purpose |
|---|---|
| `_add(results, name, status, detail, fix)` | append a result row |
| `_service_active(unit)` | `systemctl --user is-active` |
| `_disk(path)` | free/total/percent or `(-1,-1,0)` |
| `_listening_ports()` | group `ss` listeners by port |
| `_broken_symlinks(root, limit)` | walk with pruning/depth limit, return broken links |
| `_project_checks(results, root)` | Python venv, node_modules/lockfile, git state, symlinks |
| `run_checks(fix, root)` | run every check and safe repair |
| `print_results(results, as_json)` | terminal/JSON rendering |
| `free_port(port, assume_yes, force)` | list, confirm, SIGTERM then optional SIGKILL |
| `cmd(args)` / `build_parser(sub)` | CLI dispatch and arguments |

### 17.5 Safety

- `--fix` does not touch project files, git state, or user services it does not own.
- It can start services and Ollama, create directories/configs, and initialize honeytokens.
- `free-port` is the only deliberately destructive action and always asks unless `--yes`.
- Health results are advisory; read the detail before applying suggestions.

---

## 18. Screenshot helper

### 18.1 What it does

Captures a region screenshot on Wayland and optionally runs OCR. Backends tried in order:

1. XDG desktop portal (`org.freedesktop.portal.Screenshot`) via PyGObject;
2. `gnome-screenshot -a`;
3. `spectacle -r -b -n`;
4. `grim` + `slurp`.

Saved to `~/Pictures/Screenshots/ws-YYYYMMDD-HHMMSS.png`.

### 18.2 Commands

```bash
ws shot                 # capture, print path
ws shot --ocr           # capture + OCR text
ws journal shot "note"  # capture + log to the journal
ws journal shot --ai    # journal + OCR attempt
```

### 18.3 Internal functions (`wscli/shot.py`)

| Function | Purpose |
|---|---|
| `_dest()` | timestamped destination under `~/Pictures/Screenshots` |
| `_portal_capture(dest)` | D-Bus portal request/response loop (`on_response`/`on_timeout` callbacks) |
| `capture()` | try each backend, notify on total failure |
| `tesseract_available()` | check for `tesseract` |
| `ocr(path)` | run tesseract on the PNG |
| `cmd(args)` / `build_parser(sub)` | capture and optional OCR |

### 18.4 Limits

- OCR requires `tesseract`; without it, screenshots still work and OCR silently returns empty.
- The portal opens GNOME's interactive region selector; the command waits for it.
- On non-GNOME Wayland, install `grim` + `slurp`.

---

## 19. Shell integration reference

### 19.1 Hooks

File: `~/.config/workstation-suite/ws.zsh` (source: `zsh/ws.zsh`).

`preexec`:

- stores command text and `EPOCHREALTIME`;
- skips commands starting with a space (private);
- if the command matches the risky regex and cwd is allowed, prints the snapshot notice and
  runs `ws tm snapshot --cwd "$PWD" --command "$1" --reason "risky: ..."` synchronously.

`precmd`:

- computes exit code and duration;
- appends `<epoch>\t<exit>\t<duration>\t<cwd>\t<command>` to today's TSV;
- updates `last_command.tsv` unless the command is a helper (`fix`, `explain`, `??`, `ws ai`,
  `ws voice`, `voice`, `rewind`, `oops`);
- resets state.

A failed helper command does not overwrite the failure it is meant to explain.

### 19.2 Aliases and functions

| Name | Expands to |
|---|---|
| `??` | `ws ai ask` |
| `fix` | `ws ai fix` |
| `explain [cmd]` | `ws ai explain <cmd>` or the previous command |
| `rewind` | `ws tm list` |
| `oops` | `ws tm oops --cwd "$PWD"` |
| `report` | `ws journal report` |
| `standup` | `ws journal standup` |
| `heal` | `ws heal` |
| `rot` | `ws rot` |
| `voice` | `ws voice` |
| `shot` | `ws shot` |
| `guardian` | `ws guardian` |
| `netrec` | `ws netlog` |
| `workspaces` | `ws workspace` |
| `netlog` | `ws netlog events`, unless followed by a known subcommand |

Tab completion is registered with `compdef` for the top-level `ws` commands.

### 19.3 Keybindings

Installed with `bash install.sh --keybindings`:

| Binding | Command |
|---|---|
| `Super+Shift+V` | `~/.local/bin/ws voice listen` |
| `Super+Shift+G` | `~/.local/bin/ws guardian report --html --open` |
| `Super+Shift+J` | `~/.local/bin/ws journal shot` |

Stored under
`org.gnome.settings-daemon.plugins.media-keys.custom-keybindings/ws-{voice,guardian,journal-shot}/`.
Remove with `python3 scripts/install-keybindings.py --remove`.

### 19.4 PATH

The hook prepends `$HOME/.local/bin` to `PATH`, so `ws`, `whisper-cli`, and other local tools
are found.

### 19.5 Privacy switch

A leading space disables both journaling and automatic snapshots for that command:

```zsh
 echo "this is not journaled"
```

Manual `ws journal note`, screenshots, and AI calls still record when invoked explicitly.

---

## 20. Complete CLI index

```
ws
├── status [--json]
├── init
├── config
├── paths
├── prune
├── manual [--print|--path]
├── guardian
│   ├── init | daemon | check | status | trust | normal
│   ├── events [--limit N]
│   ├── allow <port|process>
│   ├── report [--html] [--open]
│   └── panic [--strict]
├── netlog
│   ├── daemon | sample | status
│   ├── around <time> [--window MIN]
│   ├── new [--hours H]
│   ├── top [--minutes M]
│   └── events [--limit N]
├── tm
│   ├── snapshot [--cwd D] [--command C] [--reason R]
│   ├── check --command C
│   ├── list [--cwd D] [--limit N]
│   ├── show <id>
│   ├── restore <id> [paths...] [--all] [--yes]
│   ├── oops [--cwd D] [--yes]
│   └── status [--cwd D]
├── journal
│   ├── timeline [--limit N] [--date D]
│   ├── note <text...>
│   ├── report [--date D] [--no-ai]
│   ├── standup [--date D] [--no-ai]
│   └── shot [text...] [--ai]
├── ai
│   ├── ask <text...>
│   ├── explain <text...>
│   ├── fix [text...] [--command C] [--cwd D] [--exit-code N]
│   ├── intent <text...>
│   └── status
├── honey
│   ├── init [--force] [--home]
│   ├── daemon | test | status
│   └── events [--limit N]
├── heal [--fix] [--json]
│   ├── scan [--json]
│   └── free-port <port> [--yes] [--force]
├── rot [--path DIR] [--full]
├── voice
│   ├── listen [--seconds N] [--text TEXT] [--no-ui] [words...]
│   ├── say [--no-ui] <text...>
│   ├── transcribe <file>
│   └── status
├── workspace | ctx
│   ├── init [--force]
│   ├── list
│   ├── name <index> <name...>
│   ├── go <index>
│   ├── apply
│   └── status
└── shot [--ocr]
```

Global: `ws --version`, `ws --help`, `ws <command> --help`.

---

## 21. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `ws: command not found` | `~/.local/bin` not on PATH for this shell | open a new terminal, or `export PATH="$HOME/.local/bin:$PATH"` |
| Aliases missing | zsh hook not sourced | `grep workstation-suite ~/.zshrc`, then open a new terminal or `source ~/.config/workstation-suite/ws.zsh` |
| Journal empty today | hook loaded after commands, or leading-space commands | open a new terminal; run a harmless command; check `ws journal timeline` |
| Panel extensions missing | Wayland loads extensions at login | log out/in once; verify `gnome-extensions list --enabled` |
| `ws workspace go` says not reachable | extension not loaded | log out/in; `ws workspace status`; check `journalctl -f -o cat /usr/bin/gnome-shell` |
| Guardian panel shows `🛡 ?` | no status file | `ws guardian init`; restart the service |
| Guardian score drops after reboot | DHCP/DNS/USB/listener changes | `ws guardian status`; trust deliberate wildcard binds |
| Guardian red after starting Docker | new wildcard listener | `ws guardian allow <port>` or `ws guardian trust` |
| Netrec stale | daemon stopped | `systemctl --user restart workstation-netrec`; `ws netlog status` |
| No new-endpoint notifications | peer is private, process is allowlisted, or 30s rate limit | expected behavior; check `ws netlog events` |
| Honey daemon exits | `inotifywait` missing | `sudo dnf install inotify-tools`; `systemctl --user restart workstation-honey` |
| Honey test shows no event | daemon not running, or event table cleared | `systemctl --user status workstation-honey`; `ws honey events` |
| Snapshot refused | directory is `$HOME`, `/`, or >4000 files | run inside a project; adjust `MAX_FILES`/`_PRUNE` |
| `oops` restores nothing | no snapshot, or files added after snapshot | `ws tm list --cwd "$PWD"`; new files must be deleted manually |
| Voice records but text is wrong | model/mic accuracy | use a larger model (`small.en`), speak closer, or type `--text` |
| Voice captures silence | wrong input device | check `wpctl status`; set the default source in GNOME Settings |
| Voice says no STT engine | `whisper-cli`/model missing | follow [STT installation](#153-stt-installation) or set `stt_command` |
| Voice transcription hangs | model cold start | first run loads the model; allow up to ~10s |
| Ollama unreachable | binary missing or port busy | `ws ai status`; `ollama serve`; check `state/ollama.log` |
| AI suggests apt/Ubuntu | model drift | prompts are Fedora-specific but small models err; verify commands |
| `fix` explains the wrong command | helper overwrote `last_command.tsv` | use `ws ai fix "error" --command ...` explicitly |
| OCR empty | `tesseract` missing | `sudo dnf install tesseract` |
| Screenshot fails | no portal/backend | install `gnome-screenshot` or `grim`+`slurp` |
| Keybinding does nothing | conflicts or not installed | check `gsettings get ... custom-keybindings`; reinstall `--keybindings` |
| Services keep restarting | bad code or missing dependency | `journalctl --user -u workstation-guardian -n 50` |
| Disk filling up | snapshots/reports/DB | `ws prune`; remove old shadow repos; `du -sh ~/.local/share/workstation-suite/*` |
| Locked out after panic strict | firewall panic mode | local console: `sudo firewall-cmd --panic-off` |
| `ws init` made Guardian green unexpectedly | it baselines and trusts current listeners | review `ws guardian events`; remove trust entries from `guardian-trusted.json` if needed |
| Extension JS error after update | stale installed copy | copy new files, log out/in |

Useful diagnostics:

```bash
ws status --json
ws heal --json
ws paths
systemctl --user --failed
journalctl --user -u workstation-guardian -u workstation-netrec -u workstation-honey -n 100
```

---

## 22. Security and privacy model

### 22.1 What leaves the machine

**Nothing**, by default:

- Guardian reads local `ss`, `ip`, `resolvectl`, `lsusb`, `journalctl`, autostart files, and
  hashes `~/.ssh/authorized_keys`.
- Network history stays in local SQLite.
- Journal stays in local files.
- AI prompts go only to the configured Ollama URL, default `http://127.0.0.1:11434`.
- Notifications are local desktop notifications.
- Reports are local files.

If you change `ai.json` `url` to a remote host, AI prompts (which may include command text)
will leave the machine. The suite does not enforce loopback on that field; you are responsible
for the change.

### 22.2 Sensitive local data

| Data | Sensitivity |
|---|---|
| Journal TSV / reports | full command text, paths, possibly secrets typed on command lines |
| `ai_log` | prompts/responses, may include error text and clipboard content |
| `last_command.tsv` | one command, used by `fix` |
| Snapshots | full copies of project files in a shadow repo |
| Honeytoken config | paths only; contents are fake |
| Guardian baseline | listener/route/DNS/USB hashes and paths, no key contents |

Protect `~/.local/state/workstation-suite` and `~/.local/share/workstation-suite` with normal
home-directory permissions. Use a leading space for commands containing secrets; clear the
AI log with `ws prune` (180-day retention) or delete rows manually.

### 22.3 Privileges

- All daemons and normal commands run as your user.
- `sudo` is requested only for optional firewall panic mode (`guardian panic --strict`,
  `guardian normal` when undoing it).
- Time Machine and Honey never need root.
- Services set `NoNewPrivileges=yes`.

### 22.4 Destructive-action gates

| Action | Gate |
|---|---|
| Restore snapshot | lists changed files, asks `[y/N]` unless `--yes` |
| `oops` | same |
| `heal free-port` | asks unless `--yes`; SIGKILL only with `--force` |
| Voice command | yes/no; risky commands require typing `RUN` |
| Firewall panic | asks before `--panic-on` |
| Guardian panic (session/mic/clipboard/banners) | immediate by design |
| Honey init `--force` | overwrites decoy/canary content only |
| Uninstall `--purge` | asks unless `--yes` |

### 22.5 Threat model

This is a **personal workstation tripwire**, not an EDR. It detects:

- new exposed services;
- changes to DNS/route/USB/autostart/SSH keys;
- unexpected outbound endpoints;
- credential-file access and ransomware-like canary activity;
- a local audit trail of commands.

It does **not** stop a root-level attacker, inspect process memory, capture packets, or protect
against physical access. A root attacker can stop services, edit SQLite, or read every file.

---

## 23. File map and customization

```
workstation-suite/
├── bin/ws                        # executable entry point
├── wscli/
│   ├── __init__.py               # version
│   ├── main.py                   # argparse wiring, status/init/config/paths/prune/manual
│   ├── util.py                   # paths, JSON, subprocess, notify, locks, ss parsing
│   ├── db.py                     # SQLite schema, helpers, retention/prune
│   ├── guardian.py               # SOC baseline/diff/score/report/panic
│   ├── netrec.py                 # socket sampler and queries
│   ├── honey.py                  # decoys, canaries, inotify watcher
│   ├── journal.py                # TSV/JSONL journal and reports
│   ├── ai.py                     # Ollama client, prompts, fix/intent/summarize
│   ├── timemachine.py            # risky detection, shadow-git snapshots/restore
│   ├── heal.py                   # health checks, safe fixes, free-port
│   ├── rot.py                    # dead code/deps/env/flags scanner
│   ├── voice.py                  # record, STT, intent, confirm, execute
│   ├── workspaces.py             # config + D-Bus client
│   └── shot.py                   # portal/fallback screenshots, OCR
├── zsh/ws.zsh                    # hooks, aliases, completion
├── systemd/                      # three user units
├── gnome-extensions/
│   ├── guardian@chiragk/         # metadata.json + extension.js
│   └── context-workspaces@chiragk/
├── scripts/
│   ├── install-keybindings.py    # add/remove Super+Shift+V/G/J
│   └── enable-extensions.py      # add/remove UUIDs in GNOME settings
├── config/                       # reference copies of JSON configs
├── install.sh                    # installer
├── uninstall.sh                  # remover (--purge)
├── README.md                     # short overview
├── MANUAL.md                     # this file
└── .gitignore
```

### Where to customize

| Want to change | Edit |
|---|---|
| Guardian interval/thresholds/allowlists | `~/.config/workstation-suite/guardian.json` |
| AI model/URL | `~/.config/workstation-suite/ai.json` |
| Voice duration/model/STT | `~/.config/workstation-suite/voice.json` |
| Workspace names/rules | `~/.config/workstation-suite/workspaces.json` |
| Honeytoken thresholds | `~/.config/workstation-suite/honey.json` |
| Risky command patterns / snapshot limits | `wscli/timemachine.py` (`RISK_PATTERN`, `MAX_FILES`, `_PRUNE`, `EXCLUDES`) |
| New-endpoint notification filter | `wscli/netrec.py` (`ALLOW_PROCESSES`) |
| Health-check rules | `wscli/heal.py` |
| Rot Radar heuristics | `wscli/rot.py` |
| Fedora/AI prompts | `wscli/ai.py` (`SHELL_SYSTEM`, `FIX_SYSTEM`, `INTENT_SYSTEM`) |
| Journal report layout | `wscli/journal.py` |
| Shell shortcuts | `zsh/ws.zsh` |

After editing Python, no reinstall is needed (the launcher is a symlink); restart affected
daemons. After editing the shell hook, re-copy it and start a new terminal. After editing an
extension, re-copy it and log out/in.

---

## Quick recipe cards

### Debug a production-like incident locally

```bash
ws netlog around "$(date -d '10 minutes ago' +%H:%M)" --window 10
ws netlog top --minutes 30
ws netlog new --hours 2
ws guardian status
ws guardian events --limit 40
```

### Start a focused coding session

```bash
ws workspace go 2
ws journal note "starting auth refactor"
ws tm snapshot --reason "before auth refactor"
# ... work ...
ws journal report
```

### Recover from a mistake

```bash
oops                         # newest snapshot in this directory
ws tm list                   # find an older one
ws tm restore 12 --yes
```

### Check for credential probing

```bash
ws honey status
ws honey events
# if something touched a decoy:
ws guardian events --limit 50
ws netlog top --minutes 60
```

### Pre-standup

```bash
ws journal standup
```

### Weekly hygiene

```bash
ws heal
ws rot --path ~/Projects/current-project
ws prune
```

---

*End of manual. Regenerate reports with `ws guardian report`, `ws journal report`, and
`ws rot`; read this file with `ws manual`.*
