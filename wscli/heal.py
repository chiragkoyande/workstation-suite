"""Self-Healing Devbox: diagnose the workstation and fix the safe things."""
from __future__ import annotations

import json
import os
import shutil
import signal
import sys
import time
from pathlib import Path

from . import ai, db, guardian, honey, netrec, workspaces
from .util import (
    CONF, DATA, DEV_PORTS, STATE, clock, confirm, ensure_dirs, human_bytes,
    is_private_ip, load_json, run, split_hostport, ss_listeners, which,
)

UNITS = (
    "workstation-guardian.service",
    "workstation-netrec.service",
    "workstation-honey.service",
    "workstation-khonshu.service",
)
UNIT_DIR = Path.home() / ".config/systemd/user"

OK, INFO, WARN, FAIL, FIXED = "ok", "info", "warn", "fail", "fixed"
ICONS = {OK: "✅", INFO: "ℹ️ ", WARN: "⚠️ ", FAIL: "❌", FIXED: "🔧"}


def _add(results: list[dict], name: str, status: str, detail: str,
         fix: str = "") -> None:
    results.append({"name": name, "status": status, "detail": detail, "fix": fix})


def _service_active(unit: str) -> str:
    return run(["systemctl", "--user", "is-active", unit], timeout=5).stdout.strip() or "unknown"


def _disk(path: Path) -> tuple[int, int, float]:
    try:
        usage = shutil.disk_usage(path)
        percent = (usage.used / usage.total * 100) if usage.total else 0.0
        return usage.free, usage.total, percent
    except OSError:
        return -1, -1, 0.0


def _listening_ports() -> dict[int, list[dict]]:
    result: dict[int, list[dict]] = {}
    for item in ss_listeners():
        _, port = split_hostport(item["local"])
        if not port.isdigit():
            continue
        result.setdefault(int(port), []).append(item)
    return result


def _broken_symlinks(root: Path, limit: int = 200) -> list[str]:
    broken = []
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in {
                ".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build",
            }]
            depth = len(Path(dirpath).relative_to(root).parts)
            if depth > 4:
                dirnames[:] = []
                continue
            for name in filenames:
                path = Path(dirpath) / name
                if path.is_symlink() and not path.exists():
                    broken.append(str(path))
                    if len(broken) >= limit:
                        return broken
    except OSError:
        pass
    return broken


def _project_checks(results: list[dict], root: Path) -> None:
    pyproject = root / "pyproject.toml"
    package = root / "package.json"
    if not pyproject.exists() and not package.exists() and not (root / ".git").exists():
        return

    if pyproject.exists():
        venv = root / ".venv"
        python = venv / "bin/python"
        if not python.exists():
            _add(results, "project-python", INFO,
                 f"{root.name}: no .venv (python {sys.version.split()[0]} available)",
                 "python3 -m venv .venv && . .venv/bin/activate && pip install -e .")
        else:
            probe = run([str(python), "-c", "import sys; print(sys.version.split()[0])"], timeout=10)
            if probe.returncode == 0:
                _add(results, "project-python", OK,
                     f"{root.name}: .venv python {probe.stdout.strip()}")
            else:
                _add(results, "project-python", WARN,
                     f"{root.name}: .venv python is broken ({probe.stderr.strip()[:120]})",
                     f"rm -rf {venv} && python3 -m venv {venv}")

    if package.exists():
        if not (root / "node_modules").exists():
            _add(results, "project-node", WARN,
                 f"{root.name}: package.json but no node_modules",
                 "npm install  # or pnpm/yarn install")
        else:
            _add(results, "project-node", OK, f"{root.name}: node_modules present")
        lock = root / "package-lock.json"
        if lock.exists():
            try:
                import json as _json
                lock_mtime = lock.stat().st_mtime
                pkg_mtime = package.stat().st_mtime
                if pkg_mtime > lock_mtime + 2:
                    _add(results, "project-node-lock", WARN,
                         "package.json is newer than package-lock.json",
                         "npm install")
            except OSError:
                pass

    git = root / ".git"
    if git.exists():
        for marker, label in (("MERGE_HEAD", "merge in progress"),
                              ("rebase-merge", "rebase in progress"),
                              ("rebase-apply", "rebase in progress")):
            if (git / marker).exists():
                _add(results, "project-git", WARN, f"{root.name}: {label}",
                     "git status / resolve, then git merge --continue")
                break
        head = run(["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
                   cwd=str(root), timeout=5)
        if head.returncode != 0:
            _add(results, "project-git-head", WARN, f"{root.name}: detached HEAD",
                 "git switch -c <branch> or git switch <branch>")
        dirty = run(["git", "status", "--porcelain"], cwd=str(root), timeout=10).stdout
        changes = len([ln for ln in dirty.splitlines() if ln.strip()])
        if changes:
            _add(results, "project-git-dirty", INFO,
                 f"{root.name}: {changes} uncommitted change(s) — time machine protects risky commands")

    broken = _broken_symlinks(root)
    if broken:
        _add(results, "project-symlinks", WARN,
             f"{root.name}: {len(broken)} broken symlink(s), e.g. {broken[0]}",
             "find . -xtype l")


def run_checks(fix: bool = False, root: Path | None = None) -> list[dict]:
    ensure_dirs()
    root = (root or Path.cwd()).resolve()
    results: list[dict] = []

    py = sys.version_info
    _add(results, "python", OK if py >= (3, 10) else FAIL,
         f"python {py.major}.{py.minor}.{py.micro}")

    missing = [p.name for p in (STATE, DATA, CONF) if not p.exists()]
    if missing:
        if fix:
            ensure_dirs()
            _add(results, "state-dirs", FIXED, "created missing state/config/data directories")
        else:
            _add(results, "state-dirs", FAIL, f"missing: {', '.join(missing)}",
                 "ws init")
    else:
        _add(results, "state-dirs", OK, "state, data and config directories exist")

    required = {"ss": "iproute", "git": "git", "inotifywait": "inotify-tools",
                "notify-send": "libnotify", "journalctl": "systemd"}
    for binary, package in required.items():
        if which(binary):
            _add(results, "tool-" + binary, OK, binary)
        else:
            _add(results, "tool-" + binary, FAIL, f"{binary} missing",
                 f"sudo dnf install {package}")

    optional = {
        "tesseract": "OCR for screenshots (sudo dnf install tesseract)",
        "whisper-cli": "voice transcription (build whisper.cpp or set stt_command)",
        "wl-copy": "clipboard helpers (sudo dnf install wl-clipboard)",
        "docker": "container dev (sudo dnf install docker-ce)",
        "gjs": "GNOME extensions",
    }
    for binary, hint in optional.items():
        _add(results, "optional-" + binary, OK if which(binary) else INFO,
             binary if which(binary) else f"{binary} not installed — {hint}")

    if ai.server_alive(0.7):
        _add(results, "ollama", OK, f"Ollama up at {ai.config()['url']}")
    else:
        if fix and (which("ollama") or (UNIT_DIR / "ollama.service").exists()):
            if ai.ensure_server():
                _add(results, "ollama", FIXED, "started Ollama on demand")
            else:
                _add(results, "ollama", WARN, "could not start Ollama",
                     "ollama serve  # or: sudo systemctl enable --now ollama")
        else:
            _add(results, "ollama", INFO, "Ollama not running (AI starts it on demand)",
                 "systemctl --user start ollama")

    available_units = [u for u in UNITS if (UNIT_DIR / u).exists()]
    failed_units = run(["systemctl", "--user", "--failed", "--no-legend", "--plain"],
                       timeout=8).stdout.splitlines()
    if failed_units:
        _add(results, "systemd-failed", WARN,
             f"{len(failed_units)} failed user unit(s): " +
             ", ".join(line.split()[0] for line in failed_units[:4]),
             "systemctl --user --failed")
    for unit in available_units:
        state = _service_active(unit)
        if state == "active":
            _add(results, "service-" + unit, OK, "active")
        else:
            if fix:
                start = run(["systemctl", "--user", "start", unit], timeout=20)
                state = _service_active(unit)
                if start.returncode == 0 and state == "active":
                    _add(results, "service-" + unit, FIXED, "started")
                    continue
            _add(results, "service-" + unit, WARN, f"not active ({state})",
                 f"systemctl --user start {unit}")
    if not available_units:
        _add(results, "services", INFO, "user services not installed",
             "bash install.sh  # or rerun it")

    hcfg = load_json(honey.CONFIG_PATH, {})
    if hcfg.get("decoys"):
        _add(results, "honeytokens", OK,
             f"{len(hcfg['decoys'])} decoy file(s), canary dir {hcfg.get('canary_dir')}")
    else:
        if fix:
            honey.init()
            _add(results, "honeytokens", FIXED, "created decoy credentials and canaries")
        else:
            _add(results, "honeytokens", WARN, "no honeytokens configured", "ws honey init")

    if workspaces.CONFIG_PATH.exists():
        _add(results, "workspaces", OK, str(workspaces.CONFIG_PATH))
    else:
        if fix:
            workspaces.ensure_config()
            _add(results, "workspaces", FIXED, "created default workspace config")
        else:
            _add(results, "workspaces", INFO, "workspace config missing", "ws workspace init")

    zshrc = Path.home() / ".zshrc"
    zsh = which("zsh")
    if zsh:
        text = zshrc.read_text(encoding="utf-8", errors="replace") if zshrc.exists() else ""
        if "workstation-suite/ws.zsh" in text:
            _add(results, "shell-hook", OK, "zsh journal/time-machine hooks installed")
        else:
            _add(results, "shell-hook", WARN,
                 "zsh hooks not sourced in ~/.zshrc (journal and auto-snapshots off)",
                 "bash install.sh")

    gfile = guardian.STATUS_PATH
    if gfile.exists():
        status = load_json(gfile, {})
        age = time.time() - float(status.get("ts", 0))
        interval = int(guardian.load_config().get("interval", 30))
        if age > max(120, interval * 4):
            _add(results, "guardian-freshness", WARN,
                 f"status is {int(age / 60)} min old",
                 "systemctl --user restart workstation-guardian.service  # or ws guardian check")
        else:
            _add(results, "guardian-freshness", OK,
                 f"score {status.get('score')} / {status.get('level')}, updated {int(age)}s ago")
    else:
        _add(results, "guardian-freshness", WARN, "no guardian status yet",
             "ws guardian init")

    newest = db.q("SELECT MAX(last_ts) AS t FROM net_intervals")[0]["t"]
    if newest and time.time() - float(newest) > 120:
        _add(results, "netrec-freshness", WARN,
             f"network samples stale ({int((time.time() - newest) / 60)} min)",
             "systemctl --user restart workstation-netrec.service")
    elif newest:
        _add(results, "netrec-freshness", OK,
             f"recording, last sample {int(time.time() - newest)}s ago")
    else:
        _add(results, "netrec-freshness", INFO, "no network samples yet",
             "ws netlog sample")

    home_free, home_total, home_pct = _disk(Path.home())
    if home_total > 0:
        if home_free < 5 * 1024 ** 3 or home_pct > 92:
            _add(results, "disk-home", WARN,
                 f"home {human_bytes(home_free)} free ({home_pct:.0f}% used)",
                 "xdg-open ~/.local/state  # inspect caches")
        else:
            _add(results, "disk-home", OK,
                 f"home {human_bytes(home_free)} free ({home_pct:.0f}% used)")
    var_free, var_total, var_pct = _disk(Path("/var"))
    if var_total > 0 and (var_free < 2 * 1024 ** 3 or var_pct > 90):
        _add(results, "disk-var", WARN,
             f"/var {human_bytes(var_free)} free ({var_pct:.0f}% used)",
             "sudo journalctl --vacuum-time=7d  # or dnf clean all")

    occupied = _listening_ports()
    dev = sorted((p, items) for p, items in occupied.items() if p in DEV_PORTS)
    if dev:
        summary = "; ".join(
            f"{p}=" + ",".join(sorted({(i['process'] or '?') for i in items}))
            for p, items in dev[:8]
        )
        _add(results, "dev-ports", INFO,
             f"dev ports in use: {summary}",
             "ws heal free-port <port>  # stops a stale dev server")
    else:
        _add(results, "dev-ports", OK, "no common dev ports occupied")

    _project_checks(results, root)

    commands_today = 0
    tsv = STATE / "journal" / (time.strftime("%Y-%m-%d") + ".tsv")
    if tsv.exists():
        commands_today = sum(1 for line in tsv.read_text(encoding="utf-8", errors="replace").splitlines() if line)
    if commands_today:
        _add(results, "journal", OK, f"{commands_today} command(s) journaled today")
    elif zsh:
        _add(results, "journal", INFO, "no commands journaled today",
             "open a new zsh session after install")

    return results


def print_results(results: list[dict], as_json: bool = False) -> None:
    if as_json:
        print(json.dumps(results, indent=2))
        return
    print(f"Self-Healing Devbox — {clock()}")
    for item in results:
        print(f'  {ICONS.get(item["status"], "·")} {item["name"]:26} {item["detail"]}')
        if item.get("fix") and item["status"] in (WARN, FAIL, INFO):
            print(f'      ↳ {item["fix"]}')
    counts = {}
    for item in results:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    print()
    print("  " + "  ".join(f"{k}: {v}" for k, v in sorted(counts.items())))
    if counts.get(FAIL):
        print("  run `ws heal --fix` to repair the safe items")
    print()


def free_port(port: int, assume_yes: bool = False, force: bool = False) -> int:
    listeners = [i for i in ss_listeners()
                 if split_hostport(i["local"])[1] == str(port)]
    if not listeners:
        print(f"port {port} is free")
        return 0
    pids = sorted({i["pid"] for i in listeners if i["pid"] > 1})
    for item in listeners:
        print(f'  {item["proto"]}/{item["local"]}  {item["process"] or "?"} pid {item["pid"]}')
    if not pids:
        print("no killable pid found (owned by another user or a kernel socket)")
        return 1
    if not assume_yes and not confirm(f"Stop {len(pids)} process(es) on port {port}?", False):
        print("cancelled")
        return 0
    for pid in pids:
        if pid in (os.getpid(), os.getppid()):
            continue
        try:
            os.kill(pid, signal.SIGTERM)
            print(f"sent SIGTERM to {pid}")
        except OSError as exc:
            print(f"cannot signal {pid}: {exc}")
    for _ in range(15):
        time.sleep(0.1)
        still = [i for i in ss_listeners() if split_hostport(i["local"])[1] == str(port)]
        if not still:
            print(f"port {port} is free")
            return 0
    if force:
        for pid in pids:
            if pid in (os.getpid(), os.getppid()):
                continue
            try:
                os.kill(pid, signal.SIGKILL)
                print(f"sent SIGKILL to {pid}")
            except OSError:
                pass
        time.sleep(0.3)
        still = [i for i in ss_listeners() if split_hostport(i["local"])[1] == str(port)]
        if not still:
            print(f"port {port} is free")
            return 0
    print(f"port {port} still in use; retry with --force")
    return 1


def cmd(args) -> int:
    action = getattr(args, "heal_action", None) or "scan"
    if action == "free-port":
        return free_port(args.port, getattr(args, "yes", False), getattr(args, "force", False))
    results = run_checks(getattr(args, "fix", False))
    print_results(results, getattr(args, "json", False))
    return 1 if any(r["status"] == FAIL for r in results) else 0


def build_parser(sub):
    p = sub.add_parser("heal", help="diagnose and repair the devbox (safe --fix)")
    p.add_argument("--fix", action="store_true", help="apply safe fixes")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    sp = p.add_subparsers(dest="heal_action")
    ps = sp.add_parser("scan", help="run all checks")
    ps.add_argument("--json", action="store_true")
    pf = sp.add_parser("free-port", help="stop whatever is listening on a port")
    pf.add_argument("port", type=int)
    pf.add_argument("--yes", action="store_true")
    pf.add_argument("--force", action="store_true", help="SIGKILL if SIGTERM fails")
    p.set_defaults(func=cmd)
    return p
