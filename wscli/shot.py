"""Wayland-friendly screenshots for the journal."""
from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

from .util import HOME, ensure_dirs, notify, run, which


def _dest() -> Path:
    folder = HOME / "Pictures" / "Screenshots"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / time.strftime("ws-%Y%m%d-%H%M%S.png")


def _portal_capture(dest: Path) -> bool:
    """Use the XDG desktop portal (GNOME 49 Wayland)."""
    try:
        import gi
        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib
    except Exception:
        return False

    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    if not bus:
        return False
    token = f"ws_{os.getpid()}_{int(time.time())}"
    sender = bus.get_unique_name()[1:].replace(".", "_")
    request_path = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"
    loop = GLib.MainLoop()
    result: dict = {}

    def on_response(_conn, _sender, _path, _iface, _signal, params):
        try:
            response, values = params.unpack()
            result["response"] = response
            result["values"] = values
        finally:
            loop.quit()

    sub = bus.signal_subscribe(
        "org.freedesktop.portal.Desktop", "org.freedesktop.portal.Request", "Response",
        request_path, None, Gio.DBusSignalFlags.NONE, on_response,
    )
    try:
        proxy = Gio.DBusProxy.new_sync(
            bus, Gio.DBusProxyFlags.NONE, None,
            "org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop",
            "org.freedesktop.portal.Screenshot", None,
        )
        options = {
            "interactive": GLib.Variant("b", True),
            "handle_token": GLib.Variant("s", token),
        }
        proxy.call_sync(
            "Screenshot", GLib.Variant("(sa{sv})", ("", options)),
            Gio.DBusCallFlags.NONE, 30000, None,
        )
    except Exception:
        bus.signal_unsubscribe(sub)
        return False

    def on_timeout():
        result["timeout"] = True
        loop.quit()
        return False

    timeout_id = GLib.timeout_add_seconds(120, on_timeout)
    loop.run()
    GLib.source_remove(timeout_id)
    bus.signal_unsubscribe(sub)

    if result.get("response") != 0 or result.get("timeout"):
        return False
    uri = (result.get("values") or {}).get("uri")
    if not uri:
        return False
    try:
        src = Gio.File.new_for_uri(uri).get_path()
        if not src:
            return False
        shutil.copy2(src, dest)
        os.unlink(src)
        return True
    except Exception:
        return False


def capture() -> Path | None:
    ensure_dirs()
    dest = _dest()
    if _portal_capture(dest):
        return dest
    if which("gnome-screenshot"):
        result = run(["gnome-screenshot", "-a", "-f", str(dest)], timeout=120)
        if result.returncode == 0 and dest.exists():
            return dest
    if which("spectacle"):
        # KDE tool: region capture, background, no notification, output file
        result = run(["spectacle", "-r", "-b", "-n", "-o", str(dest)], timeout=120)
        if result.returncode == 0 and dest.exists():
            return dest
    if which("grim") and which("slurp"):
        geometry = run(["slurp"], timeout=120).stdout.strip()
        if geometry:
            result = run(["grim", "-g", geometry, str(dest)], timeout=120)
            if result.returncode == 0 and dest.exists():
                return dest
    notify("Screenshot failed", "No working screenshot backend (portal/spectacle/grim).")
    return None


def tesseract_available() -> bool:
    return which("tesseract") is not None


def ocr(path: Path) -> str:
    if not tesseract_available():
        return ""
    result = run(["tesseract", str(path), "stdout", "-l", "eng"], timeout=120)
    return result.stdout.strip()


def cmd(args) -> int:
    path = capture()
    if path:
        print(path)
        if getattr(args, "ocr", False):
            text = ocr(path)
            if text:
                print(text)
    return 0 if path else 1


def build_parser(sub):
    p = sub.add_parser("shot", help="capture a region screenshot (journal-aware)")
    p.add_argument("--ocr", action="store_true")
    p.set_defaults(func=cmd)
    return p
