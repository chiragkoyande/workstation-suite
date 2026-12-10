# Workstation Suite

Ten local-first dev + security tools for Fedora GNOME, built around one CLI: `ws`.
No cloud, no telemetry, no API keys. AI runs through a local Ollama model.

**Full documentation:** [MANUAL.md](MANUAL.md) — every tool, command, option, config key,
internal function, and troubleshooting step. Read it anytime with `ws manual`.

```
Guardian          personal SOC: posture score, change detection, panic mode, panel
Network Recorder  remember every connection and endpoint, query any time
Honeytoken        decoy credentials + ransomware canaries with instant alerts
Context Workspaces named desktops + automatic window routing
Auto Lab Journal   every command, note and screenshot → daily Markdown report
JARVIS Shell       ?? / fix / explain, powered by local mistral
Terminal Time Machine  shadow-git snapshot before risky commands, `oops` to undo
Guardian Panel     GNOME top-bar score/events/actions
JARVIS Voice       push-to-talk → local STT → intent → confirmed command
Rot Radar          dead code, unused deps, unused env keys, orphan feature flags
Self-Healing Devbox  health scan + safe fixes, free stale dev ports
```

## Install

```bash
cd ~/Projects/workstation-suite
bash install.sh                 # add --keybindings for Super+Shift+V/G/J
```

Then:

1. Open a **new terminal** (loads `??`, `fix`, `oops`, journal hooks, auto-snapshots).
2. **Log out and back in once** so GNOME loads the Guardian and Context Workspaces panel extensions (Wayland requirement; same as any new extension).
3. Run `ws status` and `ws heal`.

Installed pieces:

- `~/.local/bin/ws` symlink to this checkout
- `~/.config/workstation-suite/ws.zsh` sourced from `~/.zshrc`
- `workstation-{guardian,netrec,honey}.service` user services
- `~/.local/share/gnome-shell/extensions/guardian@chiragk` + `context-workspaces@chiragk`
- config in `~/.config/workstation-suite`, state in `~/.local/state/workstation-suite`, reports/snapshots in `~/.local/share/workstation-suite`

## Quick start

```bash
ws status                     # dashboard for everything
ws manual                     # full manual (q to quit)
ws guardian status            # score, changes, risky listeners
ws netlog around 14:35        # what was this machine talking to?
ws netlog new --hours 48      # endpoints never seen before
ws tm list                    # snapshots taken before risky commands
oops                          # restore cwd from the latest snapshot
ws journal report             # today's lab journal + AI summary
ws workspace list             # named desktops and window rules
ws voice status               # JARVIS STT backend
ws rot --full                 # dead code in the current project
ws heal                       # health scan; ws heal --fix for safe repairs
```

## The tools

### 1. Guardian — personal SOC + GNOME panel

`ws guardian init` captures a baseline (listeners, DNS, route, USB, authorized_keys, autostart, VPN, firewall, failed auth). The daemon re-checks every 30s, diffs, writes `guardian-status.json`, and the panel extension renders it.

```bash
ws guardian status            # current posture
ws guardian check             # run a check now
ws guardian events            # event history
ws guardian allow 8080        # allow a port
ws guardian allow node        # allow a process
ws guardian report --html --open
ws guardian panic             # lock session, mute mic, clear clipboard, hide banners
ws guardian panic --strict    # + firewall panic mode (asks for sudo)
ws guardian normal            # undo
```

Config: `~/.config/workstation-suite/guardian.json` (`interval`, `allow_ports`, `allow_processes`, `expected_vpn`, `failed_auth_threshold`).

### 2. Network Flight Recorder

Samples `ss` every 5 seconds and stores connection intervals with per-socket byte counters, new-endpoint alerts, and queryable history.

```bash
ws netlog around 14:30 --window 10
ws netlog top --minutes 60
ws netlog new --hours 24
ws netlog events
ws netlog status
```

Private ranges never trigger new-endpoint notifications; loopback traffic is recorded but quiet.

### 3. Honeytoken Tripwire

Decoy AWS creds, env file, passwords, SSH key, plus 40 canary documents. `inotifywait` alerts on touch, and 10+ canary events in 10s triggers a ransomware alert.

```bash
ws honey init                 # decoys under ~/.local/share/workstation-suite/honey
ws honey init --home          # also plant decoys in ~/Projects/.env.decoy, ~/.aws, ~/.ssh
ws honey test                 # touch a decoy to verify the daemon
ws honey events
ws honey status
```

### 4. Context Workspaces

Names for each desktop plus regex window rules, applied at window creation.

```bash
ws workspace list
ws workspace name 2 "Code"
ws workspace go 2             # needs the extension loaded
ws workspace apply            # re-route existing windows
```

Config: `~/.config/workstation-suite/workspaces.json`. Rules use `class` and optional `title` regexes (case-insensitive), first match wins. The panel shows the active workspace name; click to switch. The extension exposes a small D-Bus API on `org.gnome.Shell` at `/org/chiragk/Workspaces`, so `ws workspace go/apply` work without unsafe-shell.

### 5. Auto Lab Journal

The zsh hooks write every command to `~/.local/state/workstation-suite/journal/YYYY-MM-DD.tsv` (epoch, exit, duration, cwd, command). Commands starting with a space are skipped.

```bash
ws journal timeline --limit 30
ws journal note "tried X, learned Y"
ws journal shot "dashboard bug"      # region screenshot → journal
ws journal shot --ai                 # + OCR if tesseract is installed
ws journal report                    # → ~/Documents/journal/YYYY-MM-DD.md (+ AI summary)
ws journal standup                   # Yesterday / Today / Blockers
```

### 6. JARVIS Shell

```bash
?? how do I list open ports on fedora
explain                      # explains the previous command
fix                          # diagnoses the last failed command + clipboard error text
ws ai fix "error text" --command "make" --exit-code 2
ws ai status
```

`fix` uses the last command + exit code from the shell hook and the current clipboard as error context. Copy the failing output, then run `fix`. All prompts/responses are logged locally in `ai_log`.

### 7. Terminal Time Machine

Before a risky command (`rm -rf`, `dd of=`, `mkfs`, `git reset --hard`, force-push, `DROP TABLE`, …) the zsh hook asks `ws tm` to commit the current directory into a shadow git repo under `~/.local/share/workstation-suite/timemachine/`. No root, no btrfs, no changes to your project repo.

```bash
ws tm list
ws tm show 14
ws tm restore 14 path/to/file --yes
oops                          # restore cwd from the newest snapshot
ws tm status
```

Safety: refuses `$HOME` and `/`; refuses directories with >4000 files (node_modules, .venv, build, etc. are excluded). Snapshots happen synchronously before the destructive command, so the state is safe when the command runs.

### 8. Guardian Panel (GNOME extension)

Top-bar shield shows the score (green/amber/red). Menu shows recent events and risky wildcard listeners, with actions: run check, open HTML report, panic mode, dashboard. Reads the status JSON every 5 seconds; no D-Bus required.

### 9. JARVIS Voice

```bash
ws voice listen               # 6s push-to-talk, then intent
ws voice listen --text "open my api project"
ws voice listen --no-ui --text "run uname -r"   # terminal only (no zenity/tts)
ws voice say "what is listening on 8080"
ws voice transcribe ~/note.wav
ws voice status
```

`pw-record` captures 16kHz mono; local whisper.cpp transcribes; Ollama routes the intent. Commands require confirmation (zenity). Risky commands require typing `RUN`. Answers are shown and spoken if `spd-say` exists.

Speech-to-text is optional. Without it, `ws voice listen` opens a text prompt so the intent/action pipeline still works. To install whisper.cpp:

```bash
git clone https://github.com/ggerganov/whisper.cpp ~/whisper.cpp
cmake -S ~/whisper.cpp -B ~/whisper.cpp/build && cmake --build ~/whisper.cpp/build -j
sudo cmake --install ~/whisper.cpp/build
mkdir -p ~/.local/share/whisper.cpp/models
curl -L https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.en.bin \
  -o ~/.local/share/whisper.cpp/models/ggml-base.en.bin
```

Or point `stt_command` in `~/.config/workstation-suite/voice.json` at any CLI that takes `{file}` and prints text.

### 10. Rot Radar

AST scan for Python, regex scan for JS/TS, import/usage analysis for dependencies, `.env` keys, and feature flags.

```bash
ws rot
ws rot --path ~/Projects/some-repo --full
```

Reports land in `~/.local/share/workstation-suite/reports/rot-*.md`. It is heuristic: treat findings as leads, not proof.

### Bonus: Self-Healing Devbox

```bash
ws heal                       # full scan
ws heal --fix                 # repairs safe things: dirs, services, Ollama, honeytokens
ws heal free-port 3000        # stop a stale dev server (asks first; --force = SIGKILL)
```

Checks python, required/optional tools, Ollama, services, Guardian/netrec freshness, disk space, common dev ports, broken venv/node_modules, git merge/rebase/detached HEAD, broken symlinks, failed units, and the shell hook. Destructive actions are never automatic.

## Shell shortcuts

| shortcut | action |
|---|---|
| `?? question` | `ws ai ask` |
| `fix` | fix the last failed command |
| `explain` | explain the previous command |
| `oops` | restore cwd from latest snapshot |
| `rewind` | list snapshots |
| `report` / `standup` | journal reports |
| `netlog` | network events (or `netlog around 14:00`) |
| `heal`, `rot`, `voice`, `shot` | short commands |
| `workspaces` | `ws workspace` |

With `install.sh --keybindings`: **Super+Shift+V** voice, **Super+Shift+G** Guardian HTML report, **Super+Shift+J** journal screenshot.

## Privacy

- Everything is stored locally. Guardian reads `ss`, `ip`, `resolvectl`, `lsusb`, `journalctl`, autostart files, and hashes `~/.ssh/authorized_keys` (contents are never read).
- JARVIS sends prompts only to `http://127.0.0.1:11434`, never to a cloud API.
- Journal and AI logs contain command text; protect your home directory normally. Commands prefixed with a space are not journaled.
- Honeytokens are fake credentials; do not use them anywhere.

## Configuration

| file | purpose |
|---|---|
| `~/.config/workstation-suite/guardian.json` | thresholds, allowed ports/processes, VPN expectation |
| `~/.config/workstation-suite/ai.json` | Ollama URL/model/keep-alive |
| `~/.config/workstation-suite/voice.json` | duration, whisper model, custom STT |
| `~/.config/workstation-suite/workspaces.json` | desktop names + window rules |
| `~/.config/workstation-suite/honey.json` | generated decoy paths and canary dir |

See `config/*.example.json`. Defaults are created by `ws init`; examples are reference copies.

## Troubleshooting

**Panel extensions missing after install** — Wayland only loads extensions at login. Log out/in. Verify with `gnome-extensions info guardian@chiragk` and `gnome-extensions enable context-workspaces@chiragk`. Logs: `journalctl --user -u workstation-guardian -f` or `journalctl -f -o cat /usr/bin/gnome-shell` (may need sudo).

**`ws workspace go` says extension not loaded** — same login requirement. `ws workspace status` tests the D-Bus endpoint.

**Voice falls back to typing** — no `whisper-cli`/model. Follow the whisper.cpp steps or set `stt_command`.

**OCR does nothing** — install `tesseract` (`sudo dnf install tesseract`).

**AI says Ollama unreachable** — `ollama serve` is started on demand if the binary exists. Check `ws ai status`; if needed, `sudo systemctl enable --now ollama`.

**Journal is empty** — open a new terminal after install; the hook is sourced from `~/.zshrc`. Verify: `grep workstation-suite ~/.zshrc`. Commands beginning with a space are intentionally skipped.

**Time machine refuses a directory** — over 4000 files or `$HOME`/`/`. Run inside a project or add exclusions to `wscli/timemachine.py` (`EXCLUDES`).

**Honey daemon exits** — needs `inotifywait` (`sudo dnf install inotify-tools`) and an initialized config (`ws honey init`).

**Ports** — `ws heal` lists occupied dev ports; `ws heal free-port 3000 --yes` stops the owner. Never automatic.

## Uninstall

```bash
bash uninstall.sh            # removes launcher/services/extensions/hooks, keeps data
bash uninstall.sh --purge    # also deletes config, journal, snapshots, reports, decoys
```

## Layout

```
bin/ws                 CLI entry point
wscli/                 all ten modules (stdlib + PyGObject for screenshots)
zsh/ws.zsh             journal + auto-snapshot hooks and shortcuts
systemd/               guardian, netrec, honey user services
gnome-extensions/      Guardian panel, Context Workspaces
scripts/               keybinding installer
config/                reference configs
MANUAL.md              complete manual (every command + internal function)
README.md              short overview
```
