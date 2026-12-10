// Workstation Guardian — top-bar SOC status for workstation-suite.
import GLib from 'gi://GLib';
import St from 'gi://St';
import Clutter from 'gi://Clutter';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const HOME = GLib.get_home_dir();
const STATUS_PATH = GLib.build_filenamev(
    [HOME, '.local', 'state', 'workstation-suite', 'guardian-status.json']);
const WS_BIN = GLib.build_filenamev([HOME, '.local', 'bin', 'ws']);

const COLORS = {
    green: '#8ff0a4',
    amber: '#f8e45c',
    red: '#ff7b72',
};

function readStatus() {
    try {
        const [ok, contents] = GLib.file_get_contents(STATUS_PATH);
        if (!ok)
            return null;
        return JSON.parse(new TextDecoder().decode(contents));
    } catch (e) {
        return null;
    }
}

export default class GuardianExtension extends Extension {
    enable() {
        this._indicator = new PanelMenu.Button(0.0, 'Workstation Guardian', false);
        this._label = new St.Label({
            text: '🛡 ?',
            y_align: Clutter.ActorAlign.CENTER,
        });
        this._indicator.add_child(this._label);
        this._menu = this._indicator.menu;
        this._menu.removeAll();
        this._lastDigest = '';

        Main.panel.addToStatusArea('ws-guardian', this._indicator, 0, 'right');
        this._refresh(true);

        this._timeout = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, 5, () => {
            this._refresh(false);
            return GLib.SOURCE_CONTINUE;
        });
    }

    disable() {
        if (this._timeout) {
            GLib.source_remove(this._timeout);
            this._timeout = 0;
        }
        this._indicator?.destroy();
        this._indicator = null;
        this._menu = null;
        this._label = null;
        this._lastDigest = '';
    }

    _refresh(force) {
        const status = readStatus();
        const digest = status ? JSON.stringify(status) : 'none';
        if (!force && digest === this._lastDigest)
            return;
        this._lastDigest = digest;
        this._menu.removeAll();

        if (!status) {
            this._label.set_text('🛡 ?');
            this._label.set_style('color: #9a9996; font-weight: bold;');
            this._disabled('Guardian has no status yet.');
            this._disabled('Run: ws guardian init');
            this._separator();
            this._action('Initialize guardian', 'guardian init');
            return;
        }

        const level = status.level || 'green';
        const score = Number(status.score ?? 0);
        const color = COLORS[level] || COLORS.green;
        this._label.set_text(`🛡 ${score}`);
        this._label.set_style(`color: ${color}; font-weight: bold;`);

        const summary = status.summary || 'no changes';
        this._disabled(`${level.toUpperCase()}  ${score}/100 — ${summary}`);
        const posture = `firewall ${status.firewall ?? '?'} · ` +
            `vpn ${(status.vpn || []).join(', ') || 'none'} · ` +
            `${status.listeners ?? '?'} listeners`;
        this._disabled(posture);
        this._separator();

        const events = (status.events || []).slice(-4).reverse();
        if (events.length === 0) {
            this._disabled('No recent changes');
        } else {
            for (const event of events) {
                const text = `${event.severity === 'critical' ? '●' : '○'} ${event.message}`;
                this._disabled(this._truncate(text, 90));
            }
        }
        const risky = status.risky || [];
        for (const item of risky.slice(0, 3))
            this._disabled(`⚠ ${item.proto}/${item.local} ${item.process || 'unknown'}`);
        this._separator();
        this._action('Run check now', 'guardian check');
        this._action('Open full report', 'guardian report --html --open');
        this._action('Panic mode (lock + mute)', 'guardian panic');
        this._action('Show dashboard', 'status');
    }

    _truncate(text, max) {
        return text.length > max ? `${text.slice(0, max - 1)}…` : text;
    }

    _disabled(text) {
        const item = new PopupMenu.PopupMenuItem(text);
        item.setSensitive(false);
        this._menu.addMenuItem(item);
    }

    _separator() {
        this._menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
    }

    _action(text, args) {
        const item = new PopupMenu.PopupMenuItem(text);
        item.connect('activate', () => this._run(args));
        this._menu.addMenuItem(item);
    }

    _run(args) {
        const bin = GLib.file_test(WS_BIN, GLib.FileTest.EXISTS) ? WS_BIN : 'ws';
        try {
            GLib.spawn_command_line_async(`${GLib.shell_quote(bin)} ${args}`);
        } catch (e) {
            logError(e, 'workstation-guardian: cannot spawn ws');
        }
    }
}
