"""Khonshu Dashboard — modern GTK4/libadwaita hub for every workstation tool.

Run with ``ws dashboard``. Uses only GTK4 and libadwaita already present on Fedora GNOME.
"""
from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import db, guardian, journal, workspaces
from .util import (
    CONF, DATA, HOME, STATE, clock, ensure_dirs, human_bytes, load_json,
    run as util_run, save_json, today,
)

DASH_STATUS = STATE / "dashboard-status.json"
KHONSHU_STATUS = STATE / "khonshu-status.json"
KHONSHU_LOG = STATE / "khonshu-log.jsonl"
WHISPER_SERVER_INFO = STATE / "whisper-server.json"
WS_BIN = HOME / ".local" / "bin" / "ws"
UNITS = (
    "workstation-guardian.service",
    "workstation-netrec.service",
    "workstation-honey.service",
    "workstation-khonshu.service",
)
EXT_UUIDS = ("khonshu@chiragk", "guardian@chiragk", "context-workspaces@chiragk")
PAGES = [
    ("overview", "Overview", "Everything at a glance", "view-grid-symbolic"),
    ("khonshu", "Khonshu", "Voice, hearing, speaking and actions", "audio-input-microphone-symbolic"),
    ("guardian", "Guardian", "Security posture and changes", "security-high-symbolic"),
    ("network", "Network", "What this machine is talking to", "network-wireless-symbolic"),
    ("honey", "Honey", "Canaries and decoy credentials", "dialog-warning-symbolic"),
    ("journal", "Journal", "Commands, notes and screenshots", "document-edit-symbolic"),
    ("timemachine", "Time Machine", "Snapshots and rewind points", "document-revert-symbolic"),
    ("workspaces", "Workspaces", "Named desktops and routing", "preferences-desktop-workspace-symbolic"),
    ("health", "Health", "Diagnose and repair the devbox", "emblem-ok-symbolic"),
    ("rot", "Rot Radar", "Dead code, deps and flags", "edit-clear-symbolic"),
    ("settings", "Settings", "Models, services and extensions", "emblem-system-symbolic"),
]

STATE_COLORS = {
    "listening": (0.35, 0.88, 0.58),
    "hearing": (0.38, 0.78, 1.00),
    "thinking": (0.68, 0.56, 1.00),
    "acting": (0.98, 0.80, 0.25),
    "paused": (0.60, 0.62, 0.68),
    "starting": (0.48, 0.75, 0.96),
    "error": (0.98, 0.42, 0.40),
    "off": (0.55, 0.57, 0.62),
}

DASH_CSS = """
.kh-hero {
    border-radius: 16px;
    padding: 18px 20px;
    background: linear-gradient(135deg, alpha(@accent_bg_color, 0.14), alpha(@card_bg_color, 0.95));
    border: 1px solid alpha(@accent_color, 0.22);
}
.kh-orb {
    border-radius: 999px;
    background: linear-gradient(145deg, alpha(@accent_bg_color, 0.24), alpha(@accent_bg_color, 0.08));
    border: 1px solid alpha(@accent_color, 0.35);
    font-size: 30px;
    font-weight: 700;
}
.kh-metric-card {
    border-radius: 14px;
    padding: 14px 16px;
}
.kh-metric-btn {
    padding: 0;
    border-radius: 14px;
}
.kh-pill {
    border-radius: 999px;
    padding: 3px 10px;
    font-size: 0.82em;
    font-weight: 700;
    background: alpha(@window_fg_color, 0.09);
}
.kh-pill-listening { background: alpha(#57e389, 0.22); color: #2ec27e; }
.kh-pill-hearing   { background: alpha(#62a0ea, 0.24); color: #3584e4; }
.kh-pill-thinking  { background: alpha(#c061cb, 0.22); color: #9141ac; }
.kh-pill-acting    { background: alpha(#f6d32d, 0.25); color: #c68600; }
.kh-pill-error     { background: alpha(#ed333b, 0.22); color: #e01b24; }
.kh-pill-paused    { background: alpha(#9a9996, 0.22); }
.kh-pill-off       { background: alpha(#9a9996, 0.16); }
.kh-chip {
    border-radius: 999px;
    padding: 4px 12px;
    font-size: 0.88em;
}
"""


# --------------------------------------------------------------------------
# data (no GTK imports here: the daemon uses this too)
# --------------------------------------------------------------------------

def _active_services() -> dict[str, str]:
    result = {}
    out = util_run(["systemctl", "--user", "is-active", *UNITS], timeout=5).stdout
    states = [line.strip() for line in out.splitlines() if line.strip()]
    for unit, state in zip(UNITS, states):
        result[unit] = state or "unknown"
    for unit in UNITS:
        result.setdefault(unit, "unknown")
    return result


def _recent_khonshu_log(limit: int = 10) -> list[dict]:
    if not KHONSHU_LOG.exists():
        return []
    items = []
    try:
        lines = KHONSHU_LOG.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]
    except OSError:
        return []
    for line in lines:
        try:
            items.append(json.loads(line))
        except ValueError:
            continue
    return items


def snapshot() -> dict:
    ensure_dirs()
    g = load_json(guardian.STATUS_PATH, {}) or {}
    active_net = db.q("SELECT COUNT(*) AS n FROM net_intervals WHERE end_ts IS NULL")[0]["n"]
    total_net = db.q("SELECT COUNT(*) AS n FROM net_intervals")[0]["n"]
    newest_net = db.q("SELECT MAX(last_ts) AS t FROM net_intervals")[0]["t"]
    honey_events = db.q(
        "SELECT COUNT(*) AS n FROM honey_events WHERE ts > ?", (time.time() - 86400,)
    )[0]["n"]
    honey_total = db.q("SELECT COUNT(*) AS n FROM honey_events")[0]["n"]
    tm_today = db.q(
        "SELECT COUNT(*) AS n FROM tm_events WHERE ts > ?", (time.time() - 86400,)
    )[0]["n"]
    tm_total = db.q("SELECT COUNT(*) AS n FROM tm_events")[0]["n"]
    commands = journal.commands_for(today())
    extras = journal.extras_for(today())
    failed = sum(1 for item in commands if item.get("exit") != 0)
    duration = sum(float(item.get("duration") or 0) for item in commands)
    services = _active_services()
    khonshu_st = load_json(KHONSHU_STATUS, {}) or {}
    log_entries = _recent_khonshu_log(10)
    if log_entries:
        khonshu_st["conversation"] = log_entries
        newest_log = log_entries[-1]
        if float(newest_log.get("ts", 0)) >= float(khonshu_st.get("ts", 0)):
            if newest_log.get("heard"):
                khonshu_st["last_heard"] = newest_log["heard"]
            if newest_log.get("reply"):
                khonshu_st["last_reply"] = newest_log["reply"]
            if newest_log.get("action"):
                khonshu_st["last_action"] = newest_log["action"]
    if not khonshu_st.get("ts") or (time.time() - float(khonshu_st.get("ts", 0)) > 30):
        if services.get("workstation-khonshu.service") != "active":
            khonshu_st["state"] = "off"
            khonshu_st["level"] = 0

    net_rows = db.q(
        "SELECT process, peer, SUM(MAX(0, bytes_sent - start_sent)) AS sent, "
        "SUM(MAX(0, bytes_recv - start_recv)) AS recv, COUNT(*) AS n "
        "FROM net_intervals WHERE last_ts >= ? GROUP BY process, peer "
        "ORDER BY (sent + recv) DESC LIMIT 12", (time.time() - 3600,),
    )
    guardian_events = db.q(
        "SELECT severity, message, ts FROM guardian_events ORDER BY ts DESC LIMIT 8"
    )
    honey_rows = db.q(
        "SELECT decoy, action, severity, ts FROM honey_events ORDER BY ts DESC LIMIT 8"
    )
    tm_rows = db.q("SELECT id, ts, cwd, command, status FROM tm_events "
                   "ORDER BY ts DESC LIMIT 10")
    return {
        "ts": time.time(),
        "ts_human": clock(),
        "guardian": {
            "score": g.get("score", 100),
            "level": g.get("level", "green"),
            "summary": g.get("summary", "no status yet"),
            "firewall": g.get("firewall", "?"),
            "vpn": g.get("vpn", []),
            "listeners": g.get("listeners", 0),
            "failed_auth": g.get("failed_auth", -1),
            "risky": g.get("risky", []),
            "events": [
                {"severity": row["severity"], "message": row["message"],
                 "ts": row["ts"], "ts_human": clock(row["ts"])}
                for row in guardian_events
            ],
        },
        "network": {
            "intervals": total_net,
            "active": active_net,
            "last_sample": newest_net or 0,
            "last_human": clock(newest_net) if newest_net else "never",
            "top": [
                {"process": row["process"] or "?", "peer": row["peer"],
                 "sent": row["sent"] or 0, "recv": row["recv"] or 0,
                 "sockets": row["n"]}
                for row in net_rows
            ],
        },
        "honey": {
            "events_24h": honey_events,
            "events_total": honey_total,
            "events": [
                {"decoy": Path(row["decoy"]).name, "action": row["action"],
                 "severity": row["severity"], "ts": row["ts"],
                 "ts_human": clock(row["ts"])}
                for row in honey_rows
            ],
        },
        "timemachine": {
            "snapshots_24h": tm_today,
            "snapshots_total": tm_total,
            "rows": [
                {"id": row["id"], "ts": row["ts"], "ts_human": clock(row["ts"]),
                 "cwd": row["cwd"], "name": Path(row["cwd"]).name,
                 "command": row["command"], "status": row["status"]}
                for row in tm_rows
            ],
        },
        "journal": {
            "commands": len(commands),
            "failed": failed,
            "duration": int(duration),
            "timeline": [
                {"ts": item.get("ts", 0), "cwd": item.get("cwd", ""),
                 "command": item.get("command", ""), "exit": item.get("exit", 0),
                 "when": clock(item.get("ts", 0))}
                for item in commands[-12:]
            ],
            "extras": [
                {"kind": item.get("kind", "note"), "text": item.get("text", ""),
                 "path": item.get("path", ""), "when": clock(item.get("ts", 0))}
                for item in extras[-8:]
            ],
        },
        "services": services,
        "khonshu": khonshu_st,
        "workspaces": workspaces.load(),
    }


def write_status() -> dict:
    data = snapshot()
    save_json(DASH_STATUS, data)
    return data


def _live_stack_info() -> dict:
    from . import ai, khonshu, tts, voice
    kh_cfg = khonshu.config()
    ai_cfg = ai.config()
    stt = voice.stt_backend()
    tts_st = tts.status()
    srv_meta = load_json(WHISPER_SERVER_INFO, {}) or {}
    srv_up = bool(srv_meta.get("url") and voice._server_alive(srv_meta["url"], 0.25))
    loaded_exts = util_run(["gnome-extensions", "list"], timeout=3).stdout.splitlines()
    return {
        "ollama_url": ai_cfg.get("url", "http://127.0.0.1:11434"),
        "ollama_model": kh_cfg.get("model") or ai_cfg.get("model", "mistral"),
        "ollama_up": ai.server_alive(0.35),
        "whisper_kind": stt.get("kind", "none"),
        "whisper_model": Path(str(stt.get("model"))).name if stt.get("model") else "none",
        "whisper_server": srv_up,
        "tts_backend": tts_st.get("backend", "none"),
        "tts_voice": tts_st.get("voice") or "none",
        "tts_indian": bool(tts_st.get("indian_voice")),
        "audio_source": kh_cfg.get("audio_source", "auto"),
        "resolved_source": khonshu.resolve_audio_source(str(kh_cfg.get("audio_source") or "auto")) or "default",
        "loaded_extensions": set(line.strip() for line in loaded_exts if line.strip()),
    }


def _tts_voices() -> list[dict]:
    try:
        from . import tts
        return tts.voices()
    except Exception:
        return []


def _audio_source_options() -> list[tuple[str, str]]:
    options = [
        ("auto", "Auto (Built-in Mic · keeps Bluetooth hi-fi)"),
        ("bluetooth", "Bluetooth Headset Mic (uses headset when connected)"),
        ("default", "System Default Source"),
    ]
    try:
        from . import khonshu
        for src in khonshu.list_audio_sources():
            options.append((src["name"], f"{src['label']} ({src['name'][:28]})"))
    except Exception:
        pass
    return options


# --------------------------------------------------------------------------
# GTK app
# --------------------------------------------------------------------------

def _import_gtk():
    try:
        import gi
        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango
        return Adw, Gdk, Gio, GLib, Gtk, Pango
    except Exception as exc:  # pragma: no cover - only on non-GNOME machines
        print(f"dashboard: GTK4/libadwaita unavailable: {exc}")
        print("Install: sudo dnf install gtk4 libadwaita python3-gobject")
        return None


def run(page: str = "overview") -> int:
    gtk = _import_gtk()
    if not gtk:
        return 1
    Adw, Gdk, Gio, GLib, Gtk, Pango = gtk
    smoke = bool(os.environ.get("WS_DASHBOARD_SMOKE"))

    class Dashboard(Adw.Application):
        def __init__(self):
            super().__init__(application_id="org.chiragk.Khonshu",
                             flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
            self.window = None
            self.start_page = page
            self.smoke = smoke
            self.smoke_errors = []

        def do_startup(self):
            Adw.Application.do_startup(self)
            provider = Gtk.CssProvider()
            provider.load_from_data(DASH_CSS.encode("utf-8"))
            display = Gdk.Display.get_default()
            if display:
                Gtk.StyleContext.add_provider_for_display(
                    display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        def do_activate(self):
            if self.window:
                self.window.present()
                self.window.select(self.start_page)
                return
            self.window = DashboardWindow(self, self.start_page)
            self.window.present()
            if self.smoke:
                GLib.timeout_add_seconds(2, self._smoke_done)

        def _smoke_done(self):
            if self.smoke_errors:
                print(f"dashboard smoke: {len(self.smoke_errors)} error(s)")
                for name, error in self.smoke_errors:
                    print(f"  {name}: {error}")
            else:
                print("dashboard smoke: ok")
            self.quit()
            return False

    class DashboardWindow(Adw.ApplicationWindow):
        def __init__(self, app, start_page):
            super().__init__(application=app, title="Khonshu")
            self.set_default_size(1260, 840)
            self.set_size_request(860, 580)
            self.set_icon_name("org.chiragk.Khonshu")
            self.app = app
            self.page_key = start_page
            self.labels = {}
            self.updaters = {}
            self._timers = []
            self._closed = False
            self._refreshing = False
            self._syncing_controls = False
            self._phase = 0.0
            self._live_state = "off"
            self._live_level = 0
            self._waves = []
            self._build()
            self.select(start_page)
            self.refresh()
            self._timers.append(GLib.timeout_add_seconds(3, self._tick_slow))
            self._timers.append(GLib.timeout_add(160, self._tick_wave))
            self.connect("close-request", self._on_close)

        # -- layout --------------------------------------------------------
        def _build(self):
            self.split = Adw.OverlaySplitView()
            self.split.set_sidebar_width_fraction(0.22)
            self.split.set_min_sidebar_width(220)
            self.split.set_max_sidebar_width(280)
            self.split.set_show_sidebar(True)

            sidebar = Adw.ToolbarView()
            header = Adw.HeaderBar()
            title = Adw.WindowTitle(title="Khonshu", subtitle="workstation intelligence")
            header.set_title_widget(title)
            sidebar.add_top_bar(header)

            nav = Gtk.ListBox()
            nav.set_selection_mode(Gtk.SelectionMode.SINGLE)
            nav.add_css_class("navigation-sidebar")
            nav.connect("row-selected", self._on_nav)
            self.nav = nav
            self.nav_rows = {}
            for key, name, subtitle, icon in PAGES:
                row = Adw.ActionRow(title=name, subtitle=subtitle)
                row.set_activatable(True)
                image = Gtk.Image.new_from_icon_name(icon)
                image.set_pixel_size(18)
                row.add_prefix(image)
                row.page_key = key
                nav.append(row)
                self.nav_rows[key] = row
            nav_scroll = Gtk.ScrolledWindow()
            nav_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            nav_scroll.set_child(nav)
            nav_scroll.set_vexpand(True)
            sidebar.set_content(nav_scroll)

            bottom = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            bottom.set_margin_top(10)
            bottom.set_margin_bottom(12)
            bottom.set_margin_start(12)
            bottom.set_margin_end(12)
            self.side_state = Gtk.Label(label="☾  listening", xalign=0)
            self.side_state.add_css_class("dim-label")
            bottom.append(self.side_state)
            self.side_level = Gtk.ProgressBar()
            self.side_level.set_show_text(False)
            bottom.append(self.side_level)
            talk = Gtk.Button(label="Talk to Khonshu")
            talk.add_css_class("suggested-action")
            talk.connect("clicked", self._talk_now)
            bottom.append(talk)
            listen_switch = Gtk.Switch()
            listen_switch.set_active(True)
            listen_switch.connect("state-set", self._toggle_listening)
            listen_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            label = Gtk.Label(label="Always listening", xalign=0)
            label.set_hexpand(True)
            listen_row.append(label)
            listen_row.append(listen_switch)
            bottom.append(listen_row)
            self.listen_switch = listen_switch
            sidebar.add_bottom_bar(bottom)

            content = Adw.ToolbarView()
            chead = Adw.HeaderBar()
            self.window_title = Adw.WindowTitle(title="Overview", subtitle="")
            chead.set_title_widget(self.window_title)
            self.refresh_button = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
            self.refresh_button.set_tooltip_text("Refresh now")
            self.refresh_button.connect("clicked", lambda *_: self.refresh())
            chead.pack_end(self.refresh_button)
            menu_button = Gtk.MenuButton()
            menu_button.set_icon_name("open-menu-symbolic")
            menu = Gio.Menu()
            menu.append("Read manual", "app.manual")
            menu.append("Open config folder", "app.config")
            menu.append("Open terminal", "app.terminal")
            menu.append("Quit", "app.quit")
            menu_button.set_menu_model(menu)
            chead.pack_end(menu_button)
            content.add_top_bar(chead)

            self.stack = Gtk.Stack()
            self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
            self.stack.set_transition_duration(150)
            builders = {
                "overview": self._page_overview,
                "khonshu": self._page_khonshu,
                "guardian": self._page_guardian,
                "network": self._page_network,
                "honey": self._page_honey,
                "journal": self._page_journal,
                "timemachine": self._page_timemachine,
                "workspaces": self._page_workspaces,
                "health": self._page_health,
                "rot": self._page_rot,
                "settings": self._page_settings,
            }
            for key, builder in builders.items():
                page_widget = builder()
                page_widget.set_margin_top(20)
                page_widget.set_margin_bottom(28)
                page_widget.set_margin_start(26)
                page_widget.set_margin_end(26)
                scroller = Gtk.ScrolledWindow()
                scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
                clamp = Adw.Clamp()
                clamp.set_maximum_size(1140)
                clamp.set_tightening_threshold(740)
                clamp.set_child(page_widget)
                scroller.set_child(clamp)
                self.stack.add_named(scroller, key)
            content.set_content(self.stack)
            self.split.set_content(content)
            self.split.set_sidebar(sidebar)
            self.toast_overlay = Adw.ToastOverlay()
            self.toast_overlay.set_child(self.split)
            self.set_content(self.toast_overlay)

            for action, handler in (
                ("manual", self._open_manual),
                ("config", self._open_config),
                ("terminal", lambda: self._run(["khonshu", "say", "open terminal"], "Terminal", show_output=False)),
            ):
                simple = Gio.SimpleAction.new(action, None)
                simple.connect("activate", lambda _a, _p, h=handler: h())
                self.add_action(simple)
            quit_action = Gio.SimpleAction.new("quit", None)
            quit_action.connect("activate", lambda *_: self.close())
            self.add_action(quit_action)

        # -- helpers -------------------------------------------------------
        def _on_nav(self, _listbox, row):
            if row is not None:
                self.select(row.page_key)

        def select(self, key):
            if key not in {page[0] for page in PAGES}:
                key = "overview"
            self.page_key = key
            self.stack.set_visible_child_name(key)
            meta = next(page for page in PAGES if page[0] == key)
            self.window_title.set_title(meta[1])
            self.window_title.set_subtitle(meta[2])
            row = getattr(self, "nav_rows", {}).get(key)
            if row is not None:
                self.nav.select_row(row)

        def _make_wave(self, width=180, height=34):
            area = Gtk.DrawingArea()
            area.set_content_width(width)
            area.set_content_height(height)
            area.set_draw_func(self._draw_wave)
            self._waves.append(area)
            return area

        def _draw_wave(self, _area, cr, width, height):
            state = self._live_state
            level = self._live_level
            color = STATE_COLORS.get(state, STATE_COLORS["off"])
            bars = 14
            gap = 4
            bar_w = max(3.0, (width - gap * (bars - 1)) / bars)
            alive = state in ("listening", "hearing", "thinking", "acting", "starting")
            for i in range(bars):
                wave = math.sin(self._phase + i * 0.65) * 0.5 + 0.5
                energy = (level / 100.0) if alive else 0.08
                if state == "hearing":
                    factor = max(0.18, min(1.0, 0.25 + energy * 0.85 * wave + wave * 0.15))
                elif state in ("thinking", "acting"):
                    factor = max(0.22, min(0.95, 0.28 + 0.55 * wave))
                elif alive:
                    factor = max(0.16, min(0.75, 0.16 + energy * 0.55 * wave + 0.08 * wave))
                else:
                    factor = 0.14
                bar_h = max(4.0, height * factor)
                x = i * (bar_w + gap)
                y = (height - bar_h) / 2.0
                cr.set_source_rgba(color[0], color[1], color[2], 0.92 if alive else 0.35)
                r = min(bar_w / 2.0, bar_h / 2.0)
                cr.new_sub_path()
                cr.arc(x + r, y + r, r, math.pi, 1.5 * math.pi)
                cr.arc(x + bar_w - r, y + r, r, 1.5 * math.pi, 2 * math.pi)
                cr.arc(x + bar_w - r, y + bar_h - r, r, 0, 0.5 * math.pi)
                cr.arc(x + r, y + bar_h - r, r, 0.5 * math.pi, math.pi)
                cr.close_path()
                cr.fill()

        def _set_pill(self, label_widget, state: str):
            for s in STATE_COLORS:
                label_widget.remove_css_class(f"kh-pill-{s}")
            label_widget.add_css_class(f"kh-pill-{state if state in STATE_COLORS else 'off'}")
            label_widget.set_text(state.upper())

        def _metric_card(self, title, icon, value="—", subtitle="", target_page=None):
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            box.add_css_class("kh-metric-card")
            top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            image = Gtk.Image.new_from_icon_name(icon)
            image.set_pixel_size(16)
            top.append(image)
            name = Gtk.Label(label=title, xalign=0)
            name.add_css_class("dim-label")
            name.set_hexpand(True)
            top.append(name)
            if target_page:
                arrow = Gtk.Image.new_from_icon_name("go-next-symbolic")
                arrow.set_pixel_size(14)
                arrow.add_css_class("dim-label")
                top.append(arrow)
            box.append(top)
            value_label = Gtk.Label(label=value, xalign=0)
            value_label.add_css_class("title-1")
            value_label.set_wrap(True)
            value_label.set_xalign(0)
            box.append(value_label)
            sub = Gtk.Label(label=subtitle, xalign=0)
            sub.add_css_class("dim-label")
            sub.set_wrap(True)
            sub.set_xalign(0)
            box.append(sub)
            if target_page:
                btn = Gtk.Button()
                btn.add_css_class("card")
                btn.add_css_class("kh-metric-btn")
                btn.set_child(box)
                btn.connect("clicked", lambda _b, p=target_page: self.select(p))
                return btn, value_label, sub
            box.add_css_class("card")
            return box, value_label, sub

        def _section(self, title, subtitle=""):
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            label = Gtk.Label(label=title, xalign=0)
            label.add_css_class("title-3")
            box.append(label)
            if subtitle:
                sub = Gtk.Label(label=subtitle, xalign=0)
                sub.add_css_class("dim-label")
                sub.set_wrap(True)
                box.append(sub)
            return box

        def _button(self, label, icon=None, suggested=False):
            button = Gtk.Button()
            content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=7)
            if icon:
                content.append(Gtk.Image.new_from_icon_name(icon))
            content.append(Gtk.Label(label=label))
            button.set_child(content)
            if suggested:
                button.add_css_class("suggested-action")
            return button

        def _list_box(self):
            box = Gtk.ListBox()
            box.set_selection_mode(Gtk.SelectionMode.NONE)
            box.add_css_class("boxed-list")
            return box

        def _clear(self, box):
            child = box.get_first_child()
            while child is not None:
                nxt = child.get_next_sibling()
                box.remove(child)
                child = nxt

        def _row(self, title, subtitle="", icon=None, suffix=""):
            row = Adw.ActionRow(title=title, subtitle=subtitle)
            row.set_subtitle_lines(2)
            if icon:
                image = Gtk.Image.new_from_icon_name(icon)
                image.set_pixel_size(16)
                row.add_prefix(image)
            if suffix:
                label = Gtk.Label(label=suffix)
                label.add_css_class("dim-label")
                label.add_css_class("monospace")
                row.add_suffix(label)
            return row

        def _toast(self, text):
            toast = Adw.Toast.new(text)
            toast.set_timeout(3)
            try:
                self.toast_overlay.add_toast(toast)
            except Exception:
                pass

        def _run(self, args, title, then=None, show_output=True):
            self.refresh_button.set_sensitive(False)
            thread = threading.Thread(
                target=self._run_thread, args=(list(args), title, then, show_output),
                daemon=True)
            thread.start()

        def _run_thread(self, args, title, then, show_output):
            command = [str(WS_BIN), *args] if WS_BIN.exists() else ["ws", *args]
            try:
                result = subprocess.run(command, capture_output=True, text=True, timeout=900)
                output = ((result.stdout or "") + (result.stderr or "")).strip()
                rc = result.returncode
            except Exception as exc:
                output = f"{type(exc).__name__}: {exc}"
                rc = 1
            GLib.idle_add(self._run_done, rc, output, title, then, show_output)

        def _run_done(self, rc, output, title, then, show_output):
            self.refresh_button.set_sensitive(True)
            self.refresh()
            if then:
                try:
                    then(rc, output)
                except Exception:
                    pass
            summary = output.splitlines()[-1][:90] if (output and rc == 0 and not show_output) else (
                "done" if rc == 0 else "failed"
            )
            self._toast(f"{title}: {summary}")
            if output and (show_output or rc != 0):
                self._show_output(title, output)
            return False

        def _show_output(self, title, text):
            dialog = Adw.AlertDialog(heading=title, body="")
            view = Gtk.TextView()
            view.set_editable(False)
            view.set_monospace(True)
            view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
            view.get_buffer().set_text(text[:30000])
            scroll = Gtk.ScrolledWindow()
            scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
            scroll.set_size_request(760, 420)
            scroll.set_child(view)
            dialog.set_extra_child(scroll)
            dialog.add_response("close", "Close")
            dialog.present(self)

        def _confirm(self, heading, body, on_yes, confirm_label="Continue"):
            dialog = Adw.AlertDialog(heading=heading, body=body)
            dialog.add_response("cancel", "Cancel")
            dialog.add_response("yes", confirm_label)
            dialog.set_response_appearance("yes", Adw.ResponseAppearance.DESTRUCTIVE)
            dialog.connect("response", lambda _d, response: on_yes() if response == "yes" else None)
            dialog.present(self)

        def _talk_now(self, *_):
            self._run(["khonshu", "listen"], "Khonshu listen", show_output=False)

        def _toggle_listening(self, _switch, state):
            if self._syncing_controls:
                return False
            action = "start" if state else "stop"
            self._run(["khonshu", "service", action], f"Khonshu {action}", show_output=False)
            return False

        def _open_manual(self):
            self._run(["manual", "--print"], "Manual", show_output=True)

        def _open_config(self):
            try:
                subprocess.Popen(["xdg-open", str(CONF)], start_new_session=True)
                self._toast("Opened config folder")
            except OSError as exc:
                self._toast(f"Could not open config: {exc}")

        def _tick_wave(self):
            if self._closed:
                return False
            self._phase += 0.38
            kh = load_json(KHONSHU_STATUS, {}) or {}
            age = time.time() - float(kh.get("ts") or 0)
            state = str(kh.get("state") or "off") if age <= 30 else "off"
            level = int(kh.get("level", 0) or 0) if state != "off" else 0
            self._live_state = state
            self._live_level = level
            self.side_state.set_text(f"☾  {state}")
            self.side_level.set_fraction(level / 100.0)
            if "hero_pill" in self.labels:
                self._set_pill(self.labels["hero_pill"], state)
                self.labels["hero_level"].set_fraction(level / 100.0)
            if "kh_pill" in self.labels:
                self._set_pill(self.labels["kh_pill"], state)
                self.labels["kh_level"].set_fraction(level / 100.0)
            for wave in self._waves:
                wave.queue_draw()
            return True

        def _tick_slow(self):
            if self._closed:
                return False
            self.refresh()
            return True

        def _on_close(self, *_):
            self._closed = True
            for tid in self._timers:
                GLib.source_remove(tid)
            self._timers.clear()
            return False

        # -- refresh (non-blocking worker) ---------------------------------
        def refresh(self):
            if self._refreshing:
                return
            self._refreshing = True
            threading.Thread(target=self._refresh_worker, daemon=True).start()

        def _refresh_worker(self):
            try:
                data = snapshot()
                save_json(DASH_STATUS, data)
                stack_info = _live_stack_info()
                err = ""
            except Exception as exc:
                data = None
                stack_info = None
                err = str(exc)
            GLib.idle_add(self._apply_refresh, data, stack_info, err)

        def _apply_refresh(self, data, stack_info, err):
            self._refreshing = False
            if self._closed:
                return False
            if err or not data:
                self.window_title.set_subtitle(f"refresh failed: {err}")
                return False
            self.data = data
            self.stack_info = stack_info or {}
            kh = data["khonshu"]
            state = kh.get("state", "off")
            level = int(kh.get("level", 0) or 0)
            self._live_state = state
            self._live_level = level
            self.side_state.set_text(f"☾  {state}")
            self.side_level.set_fraction(level / 100.0)
            self._syncing_controls = True
            try:
                self.listen_switch.set_active(
                    data["services"].get("workstation-khonshu.service") == "active")
            finally:
                self._syncing_controls = False
            self.window_title.set_subtitle(f"updated {data['ts_human']}")
            for updater in list(self.updaters.values()):
                try:
                    updater(data)
                except Exception as exc:
                    if getattr(self.app, "smoke", False):
                        import traceback
                        traceback.print_exc()
                        self.app.smoke_errors.append(
                            (getattr(updater, "__name__", "updater"), repr(exc)))
            return False

        # -- pages ---------------------------------------------------------
        def _page_overview(self):
            page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)

            hero = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=18)
            hero.add_css_class("kh-hero")
            orb = Gtk.Label(label="☾")
            orb.add_css_class("kh-orb")
            orb.set_size_request(76, 76)
            orb.set_xalign(0.5)
            orb.set_yalign(0.5)
            hero.append(orb)
            info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
            info.set_hexpand(True)
            top_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            eyebrow = Gtk.Label(label="KHONSHU · INDIAN ENGLISH ASSISTANT", xalign=0)
            eyebrow.add_css_class("caption")
            eyebrow.add_css_class("dim-label")
            top_row.append(eyebrow)
            pill = Gtk.Label(label="OFF")
            pill.add_css_class("kh-pill")
            self.labels["hero_pill"] = pill
            top_row.append(pill)
            info.append(top_row)
            self.labels["hero_state"] = Gtk.Label(label="Khonshu is ready", xalign=0)
            self.labels["hero_state"].add_css_class("title-2")
            info.append(self.labels["hero_state"])
            self.labels["hero_reply"] = Gtk.Label(
                label="Say “Khonshu, open terminal in workstation suite”", xalign=0)
            self.labels["hero_reply"].add_css_class("dim-label")
            self.labels["hero_reply"].set_wrap(True)
            info.append(self.labels["hero_reply"])
            wave_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            wave_row.append(self._make_wave(170, 26))
            self.labels["hero_level"] = Gtk.ProgressBar()
            self.labels["hero_level"].set_hexpand(True)
            self.labels["hero_level"].set_valign(Gtk.Align.CENTER)
            wave_row.append(self.labels["hero_level"])
            info.append(wave_row)
            hero.append(info)
            btn_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            btn_col.set_valign(Gtk.Align.CENTER)
            talk = self._button("Talk now", "audio-input-microphone-symbolic", True)
            talk.connect("clicked", self._talk_now)
            btn_col.append(talk)
            open_kh = self._button("Voice & Mic", "preferences-system-symbolic")
            open_kh.connect("clicked", lambda *_: self.select("khonshu"))
            btn_col.append(open_kh)
            hero.append(btn_col)
            page.append(hero)

            grid = Gtk.Grid()
            grid.set_column_homogeneous(True)
            grid.set_column_spacing(12)
            grid.set_row_spacing(12)
            cards = {
                "guardian": ("Guardian", "security-high-symbolic", "guardian"),
                "network": ("Network", "network-wireless-symbolic", "network"),
                "honey": ("Honey", "dialog-warning-symbolic", "honey"),
                "journal": ("Journal", "document-edit-symbolic", "journal"),
                "timemachine": ("Time Machine", "document-revert-symbolic", "timemachine"),
                "services": ("Services", "emblem-system-symbolic", "settings"),
            }
            for index, (key, (name, icon, target_page)) in enumerate(cards.items()):
                card, value, subtitle = self._metric_card(name, icon, target_page=target_page)
                self.labels[f"{key}_value"] = value
                self.labels[f"{key}_sub"] = subtitle
                grid.attach(card, index % 3, index // 3, 1, 1)
            page.append(grid)

            page.append(self._section("Quick actions", "Launch terminals, check security or run diagnostics."))
            actions = Adw.WrapBox() if hasattr(Adw, "WrapBox") else Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            if hasattr(actions, "set_child_spacing"):
                actions.set_child_spacing(8)
                actions.set_line_spacing(8)
            for label, icon, args, title, show_out in (
                ("Open terminal", "utilities-terminal-symbolic", ["khonshu", "say", "open terminal"], "Terminal", False),
                ("Security check", "security-high-symbolic", ["guardian", "check"], "Guardian check", True),
                ("Top talkers", "network-wireless-symbolic", None, "Network", False),
                ("Journal report", "document-edit-symbolic", ["journal", "report"], "Journal report", True),
                ("Heal devbox", "emblem-ok-symbolic", ["heal"], "Health scan", True),
                ("Screenshot", "camera-photo-symbolic", ["khonshu", "say", "take screenshot"], "Screenshot", False),
            ):
                button = self._button(label, icon)
                if args is None:
                    button.connect("clicked", lambda _b: self.select("network"))
                else:
                    button.connect("clicked", lambda _b, a=args, t=title, s=show_out: self._run(a, t, show_output=s))
                actions.append(button)
            page.append(actions)

            recent = self._section("Latest activity", "Newest Guardian, Honey, Journal and Khonshu events.")
            self.labels["overview_activity"] = self._list_box()
            page.append(recent)
            page.append(self.labels["overview_activity"])

            def update(data):
                g = data["guardian"]
                self.labels["guardian_value"].set_text(f"{g['score']}/100")
                self.labels["guardian_sub"].set_text(
                    f"{g['level'].upper()} · firewall {g['firewall']} · {len(g['risky'])} risky")
                n = data["network"]
                self.labels["network_value"].set_text(f"{n['active']} active")
                self.labels["network_sub"].set_text(
                    f"{n['intervals']} intervals · last {n['last_human']}")
                h = data["honey"]
                self.labels["honey_value"].set_text(f"{h['events_24h']} events")
                self.labels["honey_sub"].set_text(
                    f"{h['events_total']} all time · canaries watched")
                j = data["journal"]
                self.labels["journal_value"].set_text(f"{j['commands']} cmds")
                self.labels["journal_sub"].set_text(
                    f"{j['failed']} failed · {j['duration'] // 60}m terminal time")
                t = data["timemachine"]
                self.labels["timemachine_value"].set_text(f"{t['snapshots_total']} snaps")
                self.labels["timemachine_sub"].set_text(
                    f"{t['snapshots_24h']} in 24h · rewind ready")
                active = sum(1 for state in data["services"].values() if state == "active")
                self.labels["services_value"].set_text(f"{active}/{len(data['services'])} active")
                self.labels["services_sub"].set_text(
                    ", ".join(f"{k.split('.')[0].replace('workstation-', '')}={v}"
                              for k, v in data["services"].items()))
                kh = data["khonshu"]
                state = kh.get("state", "off")
                self._set_pill(self.labels["hero_pill"], state)
                heard = kh.get("last_heard")
                self.labels["hero_state"].set_text(
                    f"Heard: “{heard}”" if heard else f"Khonshu is {state}")
                self.labels["hero_reply"].set_text(
                    kh.get("last_reply") or "Wake word: “Khonshu” · follow-up window active after reply")
                self.labels["hero_level"].set_fraction(int(kh.get("level", 0) or 0) / 100.0)
                box = self.labels["overview_activity"]
                self._clear(box)
                rows = []
                for item in (kh.get("conversation") or [])[-2:]:
                    rows.append((f"Khonshu · {item.get('heard') or item.get('reply', '')}",
                                 item.get("ts_human", ""), "audio-input-microphone-symbolic"))
                for event in data["guardian"]["events"][:3]:
                    rows.append((f"Guardian · {event['message']}",
                                 event["ts_human"], "security-high-symbolic"))
                for event in data["honey"]["events"][:2]:
                    rows.append((f"Honey · {event['decoy']} {event['action']}",
                                 event["ts_human"], "dialog-warning-symbolic"))
                for item in data["journal"]["timeline"][-3:]:
                    rows.append((f"Journal · {item['command']}",
                                 item["when"], "document-edit-symbolic"))
                if not rows:
                    rows = [("Nothing yet — run a command or a security check.", "", "info-symbolic")]
                for title, when, icon in rows:
                    box.append(self._row(title, when, icon))

            self.updaters["overview"] = update
            return page

        def _page_khonshu(self):
            from . import khonshu as kh_mod
            kh_cfg = kh_mod.config()
            page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)

            hero = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=18)
            hero.add_css_class("kh-hero")
            orb = Gtk.Label(label="☾")
            orb.add_css_class("kh-orb")
            orb.set_size_request(86, 86)
            orb.set_xalign(0.5)
            orb.set_yalign(0.5)
            hero.append(orb)
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
            box.set_hexpand(True)
            top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            self.labels["kh_state"] = Gtk.Label(label="off", xalign=0)
            self.labels["kh_state"].add_css_class("title-2")
            top.append(self.labels["kh_state"])
            kpill = Gtk.Label(label="OFF")
            kpill.add_css_class("kh-pill")
            self.labels["kh_pill"] = kpill
            top.append(kpill)
            box.append(top)
            self.labels["kh_heard"] = Gtk.Label(label="", xalign=0)
            self.labels["kh_heard"].add_css_class("dim-label")
            self.labels["kh_heard"].set_wrap(True)
            box.append(self.labels["kh_heard"])
            self.labels["kh_reply"] = Gtk.Label(label="", xalign=0)
            self.labels["kh_reply"].set_wrap(True)
            box.append(self.labels["kh_reply"])
            wrow = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            wrow.append(self._make_wave(220, 30))
            self.labels["kh_level"] = Gtk.ProgressBar()
            self.labels["kh_level"].set_hexpand(True)
            self.labels["kh_level"].set_valign(Gtk.Align.CENTER)
            wrow.append(self.labels["kh_level"])
            box.append(wrow)
            hero.append(box)
            page.append(hero)

            talk_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            talk = self._button("Talk now", "audio-input-microphone-symbolic", True)
            talk.connect("clicked", self._talk_now)
            talk_row.append(talk)
            self.text_entry = Gtk.Entry()
            self.text_entry.set_placeholder_text("Tell Khonshu: open terminal in workstation-suite, go to downloads…")
            self.text_entry.set_hexpand(True)
            self.text_entry.connect("activate", self._send_text)
            talk_row.append(self.text_entry)
            self.dry_run_check = Gtk.CheckButton(label="Preview")
            self.dry_run_check.set_tooltip_text("Show intent JSON without running")
            talk_row.append(self.dry_run_check)
            send = self._button("Run", "document-send-symbolic")
            send.connect("clicked", self._send_text)
            talk_row.append(send)
            page.append(talk_row)

            chips = Adw.WrapBox() if hasattr(Adw, "WrapBox") else Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            if hasattr(chips, "set_child_spacing"):
                chips.set_child_spacing(6)
                chips.set_line_spacing(6)
            for cmd_text in (
                "Open terminal",
                "Open terminal in workstation suite",
                "Go to Downloads",
                "Open dashboard",
                "Security check",
                "Top talkers",
                "Health scan",
            ):
                chip = Gtk.Button(label=cmd_text)
                chip.add_css_class("kh-chip")
                chip.connect("clicked", lambda _b, c=cmd_text: self._run(["khonshu", "say", c], c, show_output=False))
                chips.append(chip)
            page.append(chips)

            page.append(self._section("Hearing & Speaking", "Tune microphone, wake word, Indian English voice and speed."))
            prefs = self._list_box()

            # Audio source selector
            self._source_options = _audio_source_options()
            src_labels = [lbl for _, lbl in self._source_options]
            self.src_dropdown = Gtk.DropDown.new_from_strings(src_labels)
            cur_src = str(kh_cfg.get("audio_source") or "auto")
            for idx, (val, _) in enumerate(self._source_options):
                if val == cur_src:
                    self.src_dropdown.set_selected(idx)
                    break
            self.src_dropdown.connect("notify::selected", self._source_changed)
            src_row = Adw.ActionRow(title="Microphone source",
                                    subtitle="Auto keeps Bluetooth hi-fi; Bluetooth uses headset mic when connected")
            src_row.add_prefix(Gtk.Image.new_from_icon_name("audio-input-microphone-symbolic"))
            src_row.add_suffix(self.src_dropdown)
            prefs.append(src_row)

            # VAD sensitivity selector
            self._sens_keys = ["high", "balanced", "noisy"]
            self.sens_dropdown = Gtk.DropDown.new_from_strings(
                ["High sensitivity (quiet room)", "Balanced (recommended)", "Noisy environment"])
            cur_sens = str(kh_cfg.get("sensitivity") or "balanced").lower()
            if cur_sens in self._sens_keys:
                self.sens_dropdown.set_selected(self._sens_keys.index(cur_sens))
            self.sens_dropdown.connect("notify::selected", self._sens_changed)
            sens_row = Adw.ActionRow(title="Hearing sensitivity",
                                     subtitle="Controls how easily voice triggers recording")
            sens_row.add_prefix(Gtk.Image.new_from_icon_name("audio-volume-medium-symbolic"))
            sens_row.add_suffix(self.sens_dropdown)
            prefs.append(sens_row)

            # Wake word switch
            wake_row = Adw.ActionRow(title="Require wake word (“Khonshu”)",
                                     subtitle="Follow-up commands stay awake for 10s after reply")
            wake_row.add_prefix(Gtk.Image.new_from_icon_name("preferences-desktop-accessibility-symbolic"))
            self.wake_switch = Gtk.Switch()
            self.wake_switch.set_valign(Gtk.Align.CENTER)
            self.wake_switch.set_active(bool(kh_cfg.get("require_wake_word", True)))
            self.wake_switch.connect("state-set", self._wake_changed)
            wake_row.add_suffix(self.wake_switch)
            prefs.append(wake_row)

            # Speak replies switch
            speak_row = Adw.ActionRow(title="Speak replies aloud",
                                      subtitle="Offline local neural Indian English speech")
            speak_row.add_prefix(Gtk.Image.new_from_icon_name("audio-speakers-symbolic"))
            self.speak_switch = Gtk.Switch()
            self.speak_switch.set_valign(Gtk.Align.CENTER)
            self.speak_switch.set_active(bool(kh_cfg.get("speak_replies", True)))
            self.speak_switch.connect("state-set", self._speak_changed)
            speak_row.add_suffix(self.speak_switch)
            prefs.append(speak_row)

            # Voice dropdown + Test voice
            self.voice_names = [v["name"] for v in _tts_voices()]
            self.voice_dropdown = Gtk.DropDown.new_from_strings(
                self.voice_names or ["no voice installed"])
            current = kh_cfg.get("tts_voice", "")
            if current in self.voice_names:
                self.voice_dropdown.set_selected(self.voice_names.index(current))
            self.voice_dropdown.connect("notify::selected", self._voice_changed)
            voice_row = Adw.ActionRow(title="Indian English voice",
                                      subtitle="Local Piper ONNX speech synthesis")
            voice_row.add_prefix(Gtk.Image.new_from_icon_name("audio-volume-high-symbolic"))
            v_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            v_box.set_valign(Gtk.Align.CENTER)
            v_box.append(self.voice_dropdown)
            test_btn = self._button("Test voice", "media-playback-start-symbolic")
            test_btn.connect("clicked", lambda *_: self._run(
                ["khonshu", "test-tts"], "Khonshu voice", show_output=False))
            v_box.append(test_btn)
            voice_row.add_suffix(v_box)
            prefs.append(voice_row)

            # Speech rate slider
            rate_row = Adw.ActionRow(title="Speech speed", subtitle="0.7x slower — 1.4x faster")
            rate_row.add_prefix(Gtk.Image.new_from_icon_name("media-seek-forward-symbolic"))
            adj = Gtk.Adjustment(value=float(kh_cfg.get("tts_rate", 1.0)),
                                 lower=0.7, upper=1.45, step_increment=0.05, page_increment=0.1)
            self.rate_scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=adj)
            self.rate_scale.set_size_request(180, -1)
            self.rate_scale.set_draw_value(True)
            self.rate_scale.set_digits(2)
            self.rate_scale.connect("value-changed", self._rate_changed)
            rate_row.add_suffix(self.rate_scale)
            prefs.append(rate_row)
            page.append(prefs)

            page.append(self._section("Conversation", "Recent voice and typed commands."))
            self.labels["kh_conversation"] = self._list_box()
            page.append(self.labels["kh_conversation"])

            page.append(self._section("Service controls", "PipeWire -> whisper-server -> Ollama -> Piper."))
            controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            for label, args in (
                ("Start", ["khonshu", "service", "start"]),
                ("Stop", ["khonshu", "service", "stop"]),
                ("Restart", ["khonshu", "service", "restart"]),
                ("Pause 5m", ["khonshu", "pause"]),
                ("Resume", ["khonshu", "resume"]),
            ):
                button = self._button(label)
                button.connect("clicked", lambda _b, a=args, t=label: self._run(a, f"Khonshu {t}", show_output=False))
                controls.append(button)
            page.append(controls)

            def update(data):
                kh = data["khonshu"]
                state = kh.get("state", "off")
                self._set_pill(self.labels["kh_pill"], state)
                extra = " · follow-up open" if kh.get("follow_up_active") else ""
                cwd_info = f" · cwd {Path(kh['cwd']).name}" if kh.get("cwd") else ""
                self.labels["kh_state"].set_text(f"☾ Khonshu · {state}{extra}{cwd_info}")
                heard = kh.get("last_heard") or "Waiting for “Khonshu…”"
                self.labels["kh_heard"].set_text(f"Heard: {heard}")
                self.labels["kh_reply"].set_text(kh.get("last_reply") or "")
                self.labels["kh_level"].set_fraction(int(kh.get("level", 0) or 0) / 100.0)
                convo = self.labels["kh_conversation"]
                self._clear(convo)
                items = list(reversed((kh.get("conversation") or [])[-8:]))
                if not items:
                    convo.append(self._row("No conversations yet.",
                                           "Say “Khonshu, open terminal” or press Talk now.",
                                           "audio-input-microphone-symbolic"))
                for item in items:
                    row = Adw.ExpanderRow(
                        title=item.get("heard", "")[:120] or "(voice)",
                        subtitle=f"{item.get('ts_human', '')} · {item.get('reply', '')[:200]}")
                    row.add_prefix(Gtk.Image.new_from_icon_name(
                        "utilities-terminal-symbolic" if item.get("action") == "open_terminal"
                        else "audio-input-microphone-symbolic"))
                    if item.get("output"):
                        row.add_row(self._row("Output", item["output"][:300]))
                    convo.append(row)

            self.updaters["khonshu"] = update
            return page

        def _update_kh_cfg(self, **changes):
            try:
                khcfg = load_json(CONF / "khonshu.json", {})
                khcfg.update(changes)
                save_json(CONF / "khonshu.json", khcfg)
            except OSError as exc:
                self._toast(f"Could not save config: {exc}")

        def _send_text(self, *_):
            text = self.text_entry.get_text().strip()
            if not text:
                return
            self.text_entry.set_text("")
            preview = self.dry_run_check.get_active()
            args = ["khonshu", "say", "--dry-run", text] if preview else ["khonshu", "say", text]
            self._run(args, f"Khonshu: {text[:36]}", show_output=preview)

        def _source_changed(self, dropdown, _param):
            idx = dropdown.get_selected()
            if 0 <= idx < len(self._source_options):
                val, lbl = self._source_options[idx]
                self._update_kh_cfg(audio_source=val)
                self._toast(f"Mic set to {lbl.split('(')[0].strip()}")

        def _sens_changed(self, dropdown, _param):
            idx = dropdown.get_selected()
            if 0 <= idx < len(self._sens_keys):
                key = self._sens_keys[idx]
                self._update_kh_cfg(sensitivity=key)
                self._toast(f"Hearing sensitivity: {key}")

        def _wake_changed(self, _switch, state):
            self._update_kh_cfg(require_wake_word=bool(state))
            self._toast("Wake word required" if state else "Always-active mode (no wake word)")
            return False

        def _speak_changed(self, _switch, state):
            self._update_kh_cfg(speak_replies=bool(state))
            vcfg = load_json(CONF / "voice.json", {})
            vcfg["speak_replies"] = bool(state)
            save_json(CONF / "voice.json", vcfg)
            self._toast("Speech replies enabled" if state else "Speech replies muted")
            return False

        def _rate_changed(self, scale):
            val = round(float(scale.get_value()), 2)
            self._update_kh_cfg(tts_rate=val)

        def _voice_changed(self, dropdown, _param):
            index = dropdown.get_selected()
            if 0 <= index < len(self.voice_names):
                name = self.voice_names[index]
                self._update_kh_cfg(tts_voice=name)
                try:
                    vcfg = load_json(CONF / "voice.json", {})
                    vcfg["tts_voice"] = name
                    save_json(CONF / "voice.json", vcfg)
                    self._toast(f"Voice set to {name}")
                except OSError as exc:
                    self._toast(f"Could not save voice: {exc}")

        def _page_guardian(self):
            page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
            card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=18)
            card.add_css_class("kh-hero")
            self.labels["g_score"] = Gtk.Label(label="—")
            self.labels["g_score"].add_css_class("title-1")
            self.labels["g_score"].set_size_request(140, -1)
            self.labels["g_score"].set_xalign(0.5)
            card.append(self.labels["g_score"])
            detail = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            detail.set_hexpand(True)
            self.labels["g_level"] = Gtk.Label(label="", xalign=0)
            self.labels["g_level"].add_css_class("title-3")
            detail.append(self.labels["g_level"])
            self.labels["g_summary"] = Gtk.Label(label="", xalign=0, wrap=True)
            detail.append(self.labels["g_summary"])
            self.labels["g_posture"] = Gtk.Label(label="", xalign=0, wrap=True)
            self.labels["g_posture"].add_css_class("dim-label")
            detail.append(self.labels["g_posture"])
            card.append(detail)
            page.append(card)
            buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            for label, args, title in (
                ("Run check", ["guardian", "check"], "Guardian check"),
                ("Report", ["guardian", "report", "--html", "--open"], "Guardian report"),
                ("Trust listeners", ["guardian", "trust"], "Guardian trust"),
            ):
                button = self._button(label)
                button.connect("clicked", lambda _b, a=args, t=title: self._run(a, t))
                buttons.append(button)
            panic = self._button("Panic", "dialog-warning-symbolic")
            panic.add_css_class("destructive-action")
            panic.connect("clicked", lambda *_: self._confirm(
                "Panic mode",
                "Lock the session, mute the microphone, clear the clipboard and hide notifications?",
                lambda: self._run(["guardian", "panic"], "Panic mode", show_output=False), "Panic"))
            buttons.append(panic)
            page.append(buttons)
            page.append(self._section("Recent changes"))
            self.labels["g_events"] = self._list_box()
            page.append(self.labels["g_events"])

            def update(data):
                g = data["guardian"]
                self.labels["g_score"].set_text(f"{g['score']}\n/100")
                self.labels["g_level"].set_text(f"{g['level'].upper()} · {g['summary']}")
                self.labels["g_summary"].set_text(
                    f"Firewall {g['firewall']} · VPN {', '.join(g['vpn']) or 'none'} · "
                    f"{g['listeners']} listeners · failed auth {g['failed_auth']}")
                risky = g["risky"]
                self.labels["g_posture"].set_text(
                    ("⚠ " + ", ".join(f"{i['proto']}/{i['local']} {i['process'] or '?'}"
                                     for i in risky[:4])) if risky else "No unexpected wildcard listeners.")
                box = self.labels["g_events"]
                self._clear(box)
                for event in g["events"]:
                    icon = "dialog-warning-symbolic" if event["severity"] == "critical" \
                        else "dialog-information-symbolic"
                    box.append(self._row(event["message"], event["ts_human"], icon,
                                         event["severity"]))
                if not g["events"]:
                    box.append(self._row("No changes recorded.", "Run a check to refresh.",
                                         "emblem-ok-symbolic"))

            self.updaters["guardian"] = update
            return page

        def _page_network(self):
            page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
            stats = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
            stats.set_homogeneous(True)
            for key, title, icon in (
                ("n_active", "Active sockets", "network-transmit-receive-symbolic"),
                ("n_total", "Recorded intervals", "document-open-recent-symbolic"),
                ("n_last", "Last sample", "preferences-system-time-symbolic"),
            ):
                card, value, sub = self._metric_card(title, icon)
                self.labels[key] = value
                self.labels[key + "_sub"] = sub
                stats.append(card)
            page.append(stats)
            buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            for label, args, title in (
                ("Top talkers", ["netlog", "top", "--minutes", "60"], "Network top"),
                ("New endpoints", ["netlog", "new", "--hours", "24"], "New endpoints"),
                ("Around now", ["netlog", "around", "now"], "Network around now"),
            ):
                button = self._button(label)
                button.connect("clicked", lambda _b, a=args, t=title: self._run(a, t))
                buttons.append(button)
            page.append(buttons)
            page.append(self._section("Top endpoints — last hour",
                                      "Bytes come from kernel socket counters."))
            self.labels["n_table"] = self._list_box()
            page.append(self.labels["n_table"])

            def update(data):
                n = data["network"]
                self.labels["n_active"].set_text(str(n["active"]))
                self.labels["n_active_sub"].set_text("currently open")
                self.labels["n_total"].set_text(str(n["intervals"]))
                self.labels["n_total_sub"].set_text("kept for 30 days")
                self.labels["n_last"].set_text(n["last_human"])
                self.labels["n_last_sub"].set_text("recorder heartbeat")
                box = self.labels["n_table"]
                self._clear(box)
                if not n["top"]:
                    box.append(self._row("No traffic recorded yet.",
                                         "The recorder samples every 5 seconds.",
                                         "network-wireless-symbolic"))
                for row in n["top"]:
                    subtitle = (f"↑ {human_bytes(row['sent'])} · ↓ {human_bytes(row['recv'])}"
                                f" · {row['sockets']} socket(s)")
                    box.append(self._row(f"{row['process']} → {row['peer']}", subtitle,
                                         "network-transmit-receive-symbolic"))

            self.updaters["network"] = update
            return page

        def _page_honey(self):
            page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
            stats = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
            stats.set_homogeneous(True)
            for key, title, icon in (
                ("h_24", "Events in 24h", "dialog-warning-symbolic"),
                ("h_total", "All recorded events", "document-open-recent-symbolic"),
                ("h_files", "Decoys + canaries", "folder-documents-symbolic"),
            ):
                card, value, sub = self._metric_card(title, icon)
                self.labels[key] = value
                self.labels[key + "_sub"] = sub
                stats.append(card)
            page.append(stats)
            buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            for label, args, title in (
                ("Test tripwire", ["honey", "test"], "Honey test"),
                ("Events", ["honey", "events"], "Honey events"),
                ("Re-plant decoys", ["honey", "init", "--force"], "Honey init"),
            ):
                button = self._button(label)
                button.connect("clicked", lambda _b, a=args, t=title: self._run(a, t))
                buttons.append(button)
            page.append(buttons)
            page.append(self._section("Recent tripwire events"))
            self.labels["h_events"] = self._list_box()
            page.append(self.labels["h_events"])

            def update(data):
                h = data["honey"]
                self.labels["h_24"].set_text(str(h["events_24h"]))
                self.labels["h_24_sub"].set_text("touches in the last day")
                self.labels["h_total"].set_text(str(h["events_total"]))
                self.labels["h_total_sub"].set_text("local only")
                self.labels["h_files"].set_text("44")
                self.labels["h_files_sub"].set_text("4 credential decoys + 40 canaries")
                box = self.labels["h_events"]
                self._clear(box)
                for event in h["events"]:
                    box.append(self._row(
                        f"{event['decoy']} · {event['action']}",
                        event["ts_human"], "dialog-warning-symbolic", event["severity"]))
                if not h["events"]:
                    box.append(self._row("No one has touched the decoys.",
                                         "That is the expected state.",
                                         "emblem-ok-symbolic"))

            self.updaters["honey"] = update
            return page

        def _page_journal(self):
            page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
            stats = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
            stats.set_homogeneous(True)
            for key, title, icon in (
                ("j_cmds", "Commands today", "utilities-terminal-symbolic"),
                ("j_failed", "Failed", "dialog-error-symbolic"),
                ("j_time", "Terminal time", "preferences-system-time-symbolic"),
            ):
                card, value, sub = self._metric_card(title, icon)
                self.labels[key] = value
                self.labels[key + "_sub"] = sub
                stats.append(card)
            page.append(stats)
            note_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            self.note_entry = Gtk.Entry()
            self.note_entry.set_placeholder_text("Add a journal note…")
            self.note_entry.set_hexpand(True)
            self.note_entry.connect("activate", self._add_note)
            note_row.append(self.note_entry)
            add = self._button("Add note", "list-add-symbolic", True)
            add.connect("clicked", self._add_note)
            note_row.append(add)
            page.append(note_row)
            buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            for label, args, title, show_out in (
                ("Build report", ["journal", "report"], "Journal report", True),
                ("Standup", ["journal", "standup"], "Standup", True),
                ("Screenshot", ["journal", "shot"], "Screenshot", False),
            ):
                button = self._button(label)
                button.connect("clicked", lambda _b, a=args, t=title, s=show_out: self._run(a, t, show_output=s))
                buttons.append(button)
            page.append(buttons)
            page.append(self._section("Notes & screenshots today"))
            self.labels["j_extras"] = self._list_box()
            page.append(self.labels["j_extras"])
            page.append(self._section("Command timeline", "Newest commands are shown first."))
            self.labels["j_timeline"] = self._list_box()
            page.append(self.labels["j_timeline"])

            def update(data):
                j = data["journal"]
                self.labels["j_cmds"].set_text(str(j["commands"]))
                self.labels["j_cmds_sub"].set_text("interactive zsh")
                self.labels["j_failed"].set_text(str(j["failed"]))
                self.labels["j_failed_sub"].set_text("non-zero exit")
                self.labels["j_time"].set_text(f"{j['duration'] // 60}m")
                self.labels["j_time_sub"].set_text(f"{j['duration'] % 60}s")
                ex_box = self.labels["j_extras"]
                self._clear(ex_box)
                for item in reversed(j.get("extras") or []):
                    ex_box.append(self._row(
                        item["text"][:160] or item["path"],
                        f"{item['when']} · {item['kind']}",
                        "camera-photo-symbolic" if item["kind"] == "shot" else "document-edit-symbolic"))
                if not j.get("extras"):
                    ex_box.append(self._row("No notes or screenshots today.", "", "document-edit-symbolic"))
                box = self.labels["j_timeline"]
                self._clear(box)
                for item in reversed(j["timeline"]):
                    icon = "dialog-error-symbolic" if item["exit"] else "utilities-terminal-symbolic"
                    box.append(self._row(
                        item["command"][:180], f"{item['when']} · {item['cwd']}",
                        icon, f"exit {item['exit']}"))
                if not j["timeline"]:
                    box.append(self._row("No commands journaled today.",
                                         "Open a new terminal and run something.",
                                         "utilities-terminal-symbolic"))

            self.updaters["journal"] = update
            return page

        def _add_note(self, *_):
            text = self.note_entry.get_text().strip()
            if text:
                self.note_entry.set_text("")
                self._run(["journal", "note", text], "Journal note", show_output=False)

        def _page_timemachine(self):
            page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
            stats = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
            stats.set_homogeneous(True)
            for key, title, icon in (
                ("t_24", "Snapshots in 24h", "document-revert-symbolic"),
                ("t_total", "All snapshots", "document-open-recent-symbolic"),
            ):
                card, value, sub = self._metric_card(title, icon)
                self.labels[key] = value
                self.labels[key + "_sub"] = sub
                stats.append(card)
            page.append(stats)
            dir_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            self.tm_path = Gtk.Entry()
            self.tm_path.set_text(os.getcwd())
            self.tm_path.set_hexpand(True)
            dir_row.append(self.tm_path)
            pick = self._button("Browse…", "folder-open-symbolic")
            pick.connect("clicked", lambda *_: self._pick_folder(self.tm_path))
            dir_row.append(pick)
            page.append(dir_row)
            buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            snap = self._button("Snapshot folder", "document-new-symbolic", True)
            snap.connect("clicked", lambda *_: self._run(
                ["tm", "snapshot", "--cwd", self.tm_path.get_text().strip() or os.getcwd(),
                 "--reason", "dashboard"], "Snapshot"))
            buttons.append(snap)
            oops = self._button("Oops (restore latest)", "document-revert-symbolic")
            oops.add_css_class("destructive-action")
            oops.connect("clicked", lambda *_: self._confirm(
                "Restore latest snapshot?",
                "This overwrites changed files in the selected directory. "
                "Files created after the snapshot are not deleted.",
                lambda: self._run(
                    ["tm", "oops", "--cwd", self.tm_path.get_text().strip() or os.getcwd(), "--yes"],
                    "Restore latest"), "Restore"))
            buttons.append(oops)
            page.append(buttons)
            page.append(self._section("Recent snapshots"))
            self.labels["t_rows"] = self._list_box()
            page.append(self.labels["t_rows"])

            def update(data):
                t = data["timemachine"]
                self.labels["t_24"].set_text(str(t["snapshots_24h"]))
                self.labels["t_24_sub"].set_text("taken automatically or manually")
                self.labels["t_total"].set_text(str(t["snapshots_total"]))
                self.labels["t_total_sub"].set_text("shadow-git repositories")
                box = self.labels["t_rows"]
                self._clear(box)
                for row in t["rows"]:
                    box.append(self._row(
                        f"[{row['id']}] {row['name']} · {row['command'][:100]}",
                        f"{row['ts_human']} · {row['cwd']} · {row['status']}",
                        "document-revert-symbolic"))
                if not t["rows"]:
                    box.append(self._row("No snapshots yet.",
                                         "Run a risky command in a project directory or click Snapshot folder.",
                                         "document-revert-symbolic"))

            self.updaters["timemachine"] = update
            return page

        def _pick_folder(self, entry_widget):
            dialog = Gtk.FileDialog()
            dialog.set_title("Choose Directory")
            def on_done(dlg, res):
                try:
                    folder = dlg.select_folder_finish(res)
                    if folder and folder.get_path():
                        entry_widget.set_text(folder.get_path())
                except Exception:
                    pass
            dialog.select_folder(self, None, on_done)

        def _page_workspaces(self):
            page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
            page.append(self._section("Switch workspace",
                                      "Click to move to a configured desktop."))
            self.labels["w_rows"] = self._list_box()
            page.append(self.labels["w_rows"])
            apply_btn = self._button("Apply window rules", "view-refresh-symbolic", True)
            apply_btn.connect("clicked", lambda *_: self._run(
                ["workspace", "apply"], "Workspace rules", show_output=False))
            page.append(apply_btn)
            page.append(self._section("Rules", "First matching rule wins."))
            self.labels["w_rules"] = self._list_box()
            page.append(self.labels["w_rules"])

            def update(data):
                names = data["workspaces"].get("names", {})
                box = self.labels["w_rows"]
                self._clear(box)
                for key, name in sorted(names.items(), key=lambda item: int(item[0])):
                    row = Adw.ActionRow(title=f"{key}. {name}",
                                        subtitle=f"Switch to workspace {key}")
                    row.set_activatable(True)
                    row.add_prefix(Gtk.Image.new_from_icon_name(
                        "preferences-desktop-workspace-symbolic"))
                    row.connect("activated", lambda _r, k=int(key): self._run(
                        ["workspace", "go", str(k)], f"Workspace {k}", show_output=False))
                    box.append(row)
                rules = self.labels["w_rules"]
                self._clear(rules)
                for rule in data["workspaces"].get("rules", []):
                    rules.append(self._row(
                        f"→ workspace {rule.get('workspace')}",
                        f"class /{rule.get('class', '')}/ · title /{rule.get('title', '')}/",
                        "preferences-desktop-workspace-symbolic"))

            self.updaters["workspaces"] = update
            return page

        def _page_health(self):
            page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
            page.append(self._section("Self-Healing Devbox",
                                      "Scan services, tools, ports, git state and disk."))
            buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            scan = self._button("Run scan", "emblem-ok-symbolic", True)
            scan.connect("clicked", lambda *_: self._run(
                ["heal", "--json"], "Health scan", self._show_health, show_output=False))
            buttons.append(scan)
            fix = self._button("Safe fixes", "system-run-symbolic")
            fix.connect("clicked", lambda *_: self._run(["heal", "--fix"], "Health fixes"))
            buttons.append(fix)
            page.append(buttons)
            self.labels["health_rows"] = self._list_box()
            self.labels["health_rows"].append(
                self._row("Click Run scan to inspect this workstation.", "", "emblem-ok-symbolic"))
            page.append(self.labels["health_rows"])
            return page

        def _show_health(self, _rc, output):
            try:
                results = json.loads(output)
            except ValueError:
                return
            box = self.labels["health_rows"]
            self._clear(box)
            icons = {"ok": "emblem-ok-symbolic", "info": "dialog-information-symbolic",
                     "warn": "dialog-warning-symbolic", "fail": "dialog-error-symbolic",
                     "fixed": "emblem-system-symbolic"}
            for item in results:
                box.append(self._row(item.get("name", ""), item.get("detail", ""),
                                     icons.get(item.get("status"), "info-symbolic"),
                                     item.get("status", "")))

        def _page_rot(self):
            page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
            page.append(self._section("Rot Radar",
                                      "Dead functions, unused dependencies, env keys and orphaned flags."))
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            self.rot_path = Gtk.Entry()
            self.rot_path.set_text(os.getcwd())
            self.rot_path.set_hexpand(True)
            row.append(self.rot_path)
            pick = self._button("Browse…", "folder-open-symbolic")
            pick.connect("clicked", lambda *_: self._pick_folder(self.rot_path))
            row.append(pick)
            scan = self._button("Scan", "edit-find-symbolic", True)
            scan.connect("clicked", lambda *_: self._run(
                ["rot", "--path", self.rot_path.get_text().strip() or os.getcwd(),
                 "--full", "--json"], "Rot Radar", self._show_rot, show_output=False))
            row.append(scan)
            page.append(row)
            self.labels["rot_rows"] = self._list_box()
            self.labels["rot_rows"].append(
                self._row("Choose a project folder and click Scan.", "", "dialog-information-symbolic"))
            page.append(self.labels["rot_rows"])
            return page

        def _show_rot(self, _rc, output):
            box = self.labels["rot_rows"]
            self._clear(box)
            try:
                report = json.loads(output)
            except ValueError:
                box.append(self._row("Scan output", output[:300], "dialog-information-symbolic"))
                return
            total = 0
            for section, items in (
                ("Unused Python", report.get("unused_python") or []),
                ("Unused JS/TS", report.get("unused_js") or []),
                ("Unused Python deps", report.get("unused_python_deps") or []),
                ("Unused JS deps", report.get("unused_js_deps") or []),
                ("Orphaned env vars", report.get("env_unused") or []),
                ("Orphaned flags", report.get("orphan_flags") or []),
            ):
                for item in items[:20]:
                    total += 1
                    if isinstance(item, dict):
                        label = item.get("name") or str(item)
                        detail = f"{section} · {item.get('file', '')}:{item.get('line', '')}"
                    else:
                        label = str(item)
                        detail = section
                    box.append(self._row(str(label), detail, "edit-clear-symbolic"))
            if total == 0:
                box.append(self._row("Clean scan — no dead code or orphaned deps flagged.",
                                     str(report.get("root", "")), "emblem-ok-symbolic"))

        def _page_settings(self):
            page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
            page.append(self._section("Local Models & Audio",
                                      "Live status of Ollama, Whisper STT and Indian English Piper TTS."))
            self.labels["set_models"] = self._list_box()
            page.append(self.labels["set_models"])

            page.append(self._section("Background Services",
                                      "Start, restart or stop workstation-suite systemd units."))
            self.labels["set_services"] = self._list_box()
            page.append(self.labels["set_services"])

            page.append(self._section("GNOME Top Bar Extensions & Shortcuts",
                                      "Wayland requires one log-out/in after first install to load new extensions."))
            self.labels["set_exts"] = self._list_box()
            page.append(self.labels["set_exts"])

            page.append(self._section("Paths & Diagnostics"))
            info = self._list_box()
            info.append(self._row("Config", str(CONF), "folder-symbolic"))
            info.append(self._row("State", str(STATE), "folder-symbolic"))
            info.append(self._row("Data", str(DATA), "folder-symbolic"))
            page.append(info)
            buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            for label, args, title in (
                ("Voice status", ["voice", "status"], "Voice status"),
                ("Khonshu status", ["khonshu", "status"], "Khonshu status"),
                ("Paths", ["paths"], "Paths"),
                ("Manual", ["manual", "--print"], "Manual"),
            ):
                button = self._button(label)
                button.connect("clicked", lambda _b, a=args, t=title: self._run(a, t))
                buttons.append(button)
            page.append(buttons)

            def update(data):
                st = getattr(self, "stack_info", {}) or {}
                mbox = self.labels["set_models"]
                self._clear(mbox)
                mbox.append(self._row(
                    "Ollama LLM",
                    f"{st.get('ollama_url', '127.0.0.1:11434')} · model {st.get('ollama_model', 'mistral')}",
                    "applications-science-symbolic",
                    "UP" if st.get("ollama_up") else "ON-DEMAND"))
                mbox.append(self._row(
                    "Whisper STT",
                    f"{st.get('whisper_kind', '?')} · {st.get('whisper_model', '—')}",
                    "audio-input-microphone-symbolic",
                    "WARM" if st.get("whisper_server") else "CLI"))
                mbox.append(self._row(
                    "Piper Indian English TTS",
                    f"{st.get('tts_backend', '?')} · {st.get('tts_voice', '—')}",
                    "audio-volume-high-symbolic",
                    "IN-EN" if st.get("tts_indian") else "FALLBACK"))
                mbox.append(self._row(
                    "Microphone Target",
                    f"setting {st.get('audio_source', 'auto')} → {st.get('resolved_source', 'default')}",
                    "audio-input-microphone-symbolic"))

                sbox = self.labels["set_services"]
                self._clear(sbox)
                for unit, state in data.get("services", {}).items():
                    short = unit.replace("workstation-", "").replace(".service", "")
                    row = Adw.ActionRow(title=f"workstation-{short}", subtitle=f"Status: {state}")
                    row.add_prefix(Gtk.Image.new_from_icon_name(
                        "emblem-ok-symbolic" if state == "active" else "dialog-warning-symbolic"))
                    btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                    btn_box.set_valign(Gtk.Align.CENTER)
                    act_btn = Gtk.Button(label="Restart" if state == "active" else "Start")
                    act_btn.connect("clicked", lambda _b, u=unit, st=state: self._run_systemctl(
                        "restart" if st == "active" else "start", u))
                    btn_box.append(act_btn)
                    if state == "active":
                        stop_btn = Gtk.Button(label="Stop")
                        stop_btn.connect("clicked", lambda _b, u=unit: self._run_systemctl("stop", u))
                        btn_box.append(stop_btn)
                    row.add_suffix(btn_box)
                    sbox.append(row)

                ebox = self.labels["set_exts"]
                self._clear(ebox)
                loaded = st.get("loaded_extensions") or set()
                for uuid in EXT_UUIDS:
                    present = uuid in loaded
                    ebox.append(self._row(
                        uuid,
                        "Loaded in GNOME Shell" if present else "Installed — log out and back in once on Wayland to activate",
                        "emblem-ok-symbolic" if present else "dialog-information-symbolic",
                        "ACTIVE" if present else "RELOG"))

            self.updaters["settings"] = update
            return page

        def _run_systemctl(self, action: str, unit: str):
            def worker():
                res = util_run(["systemctl", "--user", action, unit], timeout=15)
                GLib.idle_add(self._systemctl_done, action, unit, res.returncode)
            threading.Thread(target=worker, daemon=True).start()

        def _systemctl_done(self, action: str, unit: str, rc: int):
            self._toast(f"{unit}: {action} {'ok' if rc == 0 else 'failed'}")
            self.refresh()
            return False

    app = Dashboard()
    code = app.run([sys.argv[0]])
    return 1 if app.smoke_errors else int(code or 0)


def main(argv=None) -> int:
    import argparse
    parser = argparse.ArgumentParser(prog="ws dashboard")
    parser.add_argument("--page", default="overview",
                        choices=[page[0] for page in PAGES])
    args = parser.parse_args(argv)
    return run(args.page)


if __name__ == "__main__":
    raise SystemExit(main())
