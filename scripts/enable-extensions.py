#!/usr/bin/env python3
"""Enable/disable workstation-suite GNOME extensions without a shell restart."""
from __future__ import annotations

import sys

try:
    import gi
    gi.require_version("Gio", "2.0")
    from gi.repository import Gio
except Exception as exc:  # pragma: no cover
    print(f"extensions: PyGObject/Gio unavailable: {exc}")
    raise SystemExit(1)

UUIDS = ["guardian@chiragk", "context-workspaces@chiragk", "khonshu@chiragk"]
remove = "--remove" in sys.argv

shell = Gio.Settings.new("org.gnome.shell")
enabled = list(shell.get_strv("enabled-extensions"))

if remove:
    enabled = [uuid for uuid in enabled if uuid not in UUIDS]
    shell.set_strv("enabled-extensions", enabled)
    Gio.Settings.sync()
    print("extensions removed from enabled-extensions")
    raise SystemExit(0)

added = []
for uuid in UUIDS:
    if uuid not in enabled:
        enabled.append(uuid)
        added.append(uuid)
shell.set_strv("enabled-extensions", enabled)

try:
    if shell.get_boolean("disable-user-extensions"):
        shell.set_boolean("disable-user-extensions", False)
        print("user extensions were disabled globally; enabled them")
except Exception:
    pass

Gio.Settings.sync()
if added:
    print("enabled at next login: " + ", ".join(added))
else:
    print("extensions already in the enabled list")
