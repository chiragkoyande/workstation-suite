"""Context Workspaces: named desktops plus automatic window routing."""
from __future__ import annotations

import json
import os
from pathlib import Path

from .util import CONF, ensure_dirs, load_json, run, save_json, which

CONFIG_PATH = CONF / "workspaces.json"

DEFAULT = {
    "names": {
        "1": "Comms",
        "2": "Code",
        "3": "Web",
        "4": "Security",
        "5": "Media",
        "6": "Scratch",
    },
    "rules": [
        {"class": "slack|discord|telegram|signal|thunderbird", "title": "", "workspace": 1},
        {"class": "code|zed|cursor|jetbrains|idea|pycharm|webstorm", "title": "", "workspace": 2},
        {"class": "firefox|chromium|chrome|epiphany", "title": "github|gitlab|stackoverflow|localhost|127\\.0\\.0\\.1", "workspace": 2},
        {"class": "firefox|chromium|chrome|epiphany", "title": "", "workspace": 3},
        {"class": "wireshark|virt-manager|burpsuite|nmap|org\\.gnome\\.nmap|gnome-nettool", "title": "", "workspace": 4},
        {"class": "spotify|vlc|mpv|totem|rhythmbox", "title": "", "workspace": 5},
        {"class": "org\\.gnome\\.terminal|org\\.gnome\\.ptyxis|ptyxis|kgx|console|kitty|alacritty|foot|wezterm|terminator|tilix", "title": "", "workspace": 6},
    ],
    "show_panel_label": True,
}


def ensure_config(force: bool = False) -> Path:
    ensure_dirs()
    if force or not CONFIG_PATH.exists():
        save_json(CONFIG_PATH, DEFAULT)
        print(f"workspace config written: {CONFIG_PATH}")
    else:
        print(f"workspace config already exists: {CONFIG_PATH}")
    return CONFIG_PATH


def load() -> dict:
    cfg = json.loads(json.dumps(DEFAULT))
    data = load_json(CONFIG_PATH, {})
    if isinstance(data, dict):
        if isinstance(data.get("names"), dict):
            cfg["names"] = {str(k): str(v) for k, v in data["names"].items()}
        if isinstance(data.get("rules"), list):
            cfg["rules"] = data["rules"]
        cfg["show_panel_label"] = bool(data.get("show_panel_label", True))
    return cfg


def save(cfg: dict) -> None:
    save_json(CONFIG_PATH, cfg)


def _dbus(method: str, *arguments: str) -> tuple[bool, str]:
    if not which("gdbus"):
        return False, "gdbus not installed"
    result = run([
        "gdbus", "call", "--session", "--dest", "org.gnome.Shell",
        "--object-path", "/org/chiragk/Workspaces",
        "--method", f"org.chiragk.Workspaces.{method}", *arguments,
    ], timeout=8)
    if result.returncode != 0:
        message = (result.stderr or result.stdout).strip().splitlines()
        return False, message[0] if message else "extension is not loaded"
    return True, result.stdout.strip()


def _reload_extension() -> None:
    _dbus("Reload")


def list_() -> None:
    cfg = load()
    print(f"config: {CONFIG_PATH}")
    current = None
    ok, out = _dbus("Status")
    if ok:
        try:
            current = int(out.strip("()'\" \n").split(",")[0])
        except (ValueError, IndexError):
            current = None
    for index in sorted(cfg["names"], key=lambda v: int(v) if str(v).isdigit() else 99):
        name = cfg["names"][index]
        marker = "→" if current is not None and int(index) == current else " "
        print(f'  {marker} {index}: {name}')
    if cfg["rules"]:
        print("\nwindow rules (first match wins):")
        for rule in cfg["rules"]:
            cls = rule.get("class") or "*"
            title = rule.get("title") or ""
            print(f'  {rule.get("workspace", "?")} ← class /{cls}/'
                  + (f' title /{title}/' if title else ""))
    else:
        print("\nno window rules")


def set_name(index: int, name: str) -> None:
    if index < 1:
        print("workspace indexes start at 1")
        return
    cfg = load()
    cfg["names"][str(index)] = name
    save(cfg)
    _reload_extension()
    print(f"workspace {index} → {name}")


def go(index: int) -> int:
    if index < 1:
        print("workspace indexes start at 1")
        return 1
    ok, out = _dbus("Activate", str(index - 1))
    if not ok:
        print(f"cannot switch: {out}")
        print("GNOME extensions only load after logout/login on Wayland. "
              "Load it with: gnome-extensions enable context-workspaces@chiragk")
        return 1
    print(f"workspace {index} active")
    return 0


def apply_rules() -> int:
    ok, out = _dbus("ApplyRules")
    if not ok:
        print(f"cannot apply rules: {out}")
        print("the extension is not running yet (logout/login after install)")
        return 1
    print(out.strip("()'\""))
    return 0


def status() -> None:
    ok, out = _dbus("Status")
    if ok:
        print(f"context-workspaces extension: loaded — {out}")
    else:
        print(f"context-workspaces extension: not reachable ({out})")
    print(f"config: {CONFIG_PATH}")


def cmd(args) -> int:
    action = getattr(args, "workspace_action", "list") or "list"
    if action == "init":
        ensure_config(getattr(args, "force", False))
    elif action == "list":
        list_()
    elif action == "name":
        set_name(args.index, " ".join(args.name))
    elif action == "go":
        return go(args.index)
    elif action == "apply":
        return apply_rules()
    elif action == "status":
        status()
    return 0


def build_parser(sub):
    p = sub.add_parser("workspace", aliases=["ctx"],
                       help="named workspaces + automatic window routing")
    sp = p.add_subparsers(dest="workspace_action")
    pi = sp.add_parser("init")
    pi.add_argument("--force", action="store_true")
    sp.add_parser("list", help="show names and routing rules")
    pn = sp.add_parser("name", help="rename a workspace")
    pn.add_argument("index", type=int)
    pn.add_argument("name", nargs="+")
    pg = sp.add_parser("go", help="switch workspace (needs extension)")
    pg.add_argument("index", type=int)
    sp.add_parser("apply", help="move existing windows using the rules")
    sp.add_parser("status", help="is the extension reachable?")
    p.set_defaults(func=cmd)
    return p
