#!/usr/bin/env python3
"""Install GNOME custom keybindings for workstation-suite (idempotent)."""
from __future__ import annotations

import sys
from pathlib import Path

try:
    import gi
    gi.require_version("Gio", "2.0")
    from gi.repository import Gio
except Exception as exc:  # pragma: no cover
    print(f"keybindings: PyGObject/Gio unavailable: {exc}")
    raise SystemExit(1)

HOME = Path.home()
WS = HOME / ".local" / "bin" / "ws"
BASE = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings"

BINDINGS = [
    ("ws-voice", "Khonshu: talk now", "<Super><Shift>v",
     f"{WS} khonshu listen"),
    ("ws-dashboard", "Khonshu: open dashboard", "<Super><Shift>d",
     f"{WS} dashboard"),
    ("ws-guardian", "Workstation: Guardian report", "<Super><Shift>g",
     f"{WS} guardian report --html --open"),
    ("ws-journal-shot", "Workstation: journal screenshot", "<Super><Shift>j",
     f"{WS} journal shot"),
    ("ws-headset-play", "Khonshu: headset Play/Pause double-tap", "XF86AudioPlay",
     f"{WS} khonshu headset-tap --key play"),
    ("ws-headset-pause", "Khonshu: headset Pause double-tap", "XF86AudioPause",
     f"{WS} khonshu headset-tap --key pause"),
]


def main() -> int:
    settings = Gio.Settings.new("org.gnome.settings-daemon.plugins.media-keys")
    paths = list(settings.get_strv("custom-keybindings"))
    our_paths = {f"{BASE}/{slug}/" for slug, *_ in BINDINGS}

    if "--remove" in sys.argv:
        paths = [path for path in paths if path not in our_paths]
        settings.set_strv("custom-keybindings", paths)
        settings.reset("play-static")
        settings.reset("pause-static")
        Gio.Settings.sync()
        print("workstation-suite keybindings removed")
        return 0

    # Release static Play/Pause grabs so custom double-tap handlers can catch AVRCP presses.
    settings.set_strv("play-static", [])
    settings.set_strv("pause-static", [])

    for slug, name, binding, command in BINDINGS:
        path = f"{BASE}/{slug}/"
        if path not in paths:
            paths.append(path)
        child = Gio.Settings.new_with_path(
            "org.gnome.settings-daemon.plugins.media-keys.custom-keybinding", path)
        child.set_string("name", name)
        child.set_string("command", command)
        child.set_string("binding", binding)
        print(f"  {binding:18} {name}")

    settings.set_strv("custom-keybindings", paths)
    Gio.Settings.sync()
    print("keybindings installed (Super+Shift+V talk, D dashboard, G report, J screenshot)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
