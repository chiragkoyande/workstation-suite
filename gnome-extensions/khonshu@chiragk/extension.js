// Khonshu — always-listening local assistant & workstation hub in the GNOME top bar.
//
// Reads the local state written by `ws khonshu` / `ws dashboard` and exposes
// voice controls, quick commands and every workstation tool from one menu.
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import St from 'gi://St';
import Clutter from 'gi://Clutter';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const HOME = GLib.get_home_dir();
const STATE_DIR = GLib.build_filenamev(
    [HOME, '.local', 'state', 'workstation-suite']);
const KHONSHU_PATH = GLib.build_filenamev([STATE_DIR, 'khonshu-status.json']);
const DASH_PATH = GLib.build_filenamev([STATE_DIR, 'dashboard-status.json']);
const CONF_DIR = GLib.build_filenamev([HOME, '.config', 'workstation-suite']);
const WS_BIN = GLib.build_filenamev([HOME, '.local', 'bin', 'ws']);

const COLORS = {
    starting: [0.48, 0.78, 0.98],
    listening: [0.35, 0.88, 0.58],
    hearing: [0.38, 0.78, 1.00],
    thinking: [0.72, 0.60, 1.00],
    acting: [0.98, 0.84, 0.30],
    paused: [0.62, 0.62, 0.66],
    error: [1.00, 0.46, 0.44],
    off: [0.58, 0.60, 0.64],
};
const LABELS = {
    starting: 'starting',
    listening: 'listening',
    hearing: 'hearing',
    thinking: 'thinking',
    acting: 'working',
    paused: 'paused',
    error: 'error',
    off: 'off',
};

function readJson(path) {
    try {
        const [ok, contents] = GLib.file_get_contents(path);
        if (!ok)
            return null;
        return JSON.parse(new TextDecoder().decode(contents));
    } catch (e) {
        return null;
    }
}

function truncate(text, max) {
    const value = String(text || '').replace(/\s+/g, ' ').trim();
    return value.length > max ? `${value.slice(0, max - 1)}…` : value;
}

function clock(ts) {
    if (!ts)
        return 'never';
    try {
        return GLib.DateTime.new_from_unix_local(Math.floor(ts)).format('%H:%M');
    } catch (e) {
        return '—';
    }
}

function rgba(color, alpha = 1.0) {
    return `rgba(${Math.round(color[0] * 255)}, ${Math.round(color[1] * 255)}, ` +
        `${Math.round(color[2] * 255)}, ${alpha})`;
}

export default class KhonshuExtension extends Extension {
    enable() {
        this._status = {};
        this._dash = {};
        this._lastStructureKey = '';
        this._phase = 0;

        this._indicator = new PanelMenu.Button(0.0, 'Khonshu assistant', false);
        const box = new St.BoxLayout({
            style_class: 'panel-status-menu-box khonshu-panel-box',
            y_align: Clutter.ActorAlign.CENTER,
        });
        this._icon = new St.Icon({
            icon_name: 'audio-input-microphone-symbolic',
            style_class: 'system-status-icon',
        });
        this._label = new St.Label({
            text: 'Khonshu',
            y_align: Clutter.ActorAlign.CENTER,
        });
        this._wave = new St.DrawingArea({y_align: Clutter.ActorAlign.CENTER});
        this._wave.set_size(38, 16);
        this._wave.connect('repaint', area => this._drawWave(area));

        box.add_child(this._icon);
        box.add_child(this._label);
        box.add_child(this._wave);
        this._indicator.add_child(box);
        this._menu = this._indicator.menu;
        this._menu.connect('open-state-changed', (_menu, open) => {
            if (open)
                this._refresh(true);
        });

        Main.panel.addToStatusArea('khonshu', this._indicator, 0, 'right');
        this._buildMenu();
        this._refresh(true);

        this._timeout = GLib.timeout_add_seconds(
            GLib.PRIORITY_DEFAULT, 2, () => {
                this._refresh(false);
                return GLib.SOURCE_CONTINUE;
            });
        this._pulse = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 180, () => {
            this._phase += 0.42;
            const state = this._state();
            if (state === 'listening' || state === 'hearing' ||
                state === 'thinking' || state === 'acting' || state === 'starting')
                this._wave?.queue_repaint();
            return GLib.SOURCE_CONTINUE;
        });
    }

    disable() {
        if (this._timeout) {
            GLib.source_remove(this._timeout);
            this._timeout = 0;
        }
        if (this._pulse) {
            GLib.source_remove(this._pulse);
            this._pulse = 0;
        }
        this._indicator?.destroy();
        this._indicator = null;
        this._menu = null;
        this._icon = null;
        this._label = null;
        this._wave = null;
        this._widgets = null;
        this._lastStructureKey = '';
    }

    // ---- status ----------------------------------------------------------
    _state() {
        const status = this._status || {};
        let state = String(status.state || 'off');
        const age = Date.now() / 1000 - Number(status.ts || 0);
        if (!status.ts || age > 30)
            return 'off';
        if (!Object.prototype.hasOwnProperty.call(LABELS, state))
            state = 'listening';
        return state;
    }

    _isPaused() {
        return Boolean(this._status?.paused) ||
            (Number(this._status?.paused_until || 0) > Date.now() / 1000);
    }

    _refresh(force) {
        this._status = readJson(KHONSHU_PATH) || {};
        this._dash = readJson(DASH_PATH) || {};
        const state = this._state();
        const color = COLORS[state] || COLORS.off;

        if (this._label) {
            const gScore = this._dash.guardian?.score;
            const badge = gScore !== undefined ? ` · ${gScore}` : '';
            this._label.set_text(
                state === 'listening'
                    ? `Khonshu${badge}`
                    : `Khonshu · ${LABELS[state] || state}`);
        }
        if (this._icon)
            this._icon.set_style(`color: ${rgba(color)};`);
        this._wave?.queue_repaint();

        const wsNames = JSON.stringify(this._dash.workspaces?.names || {});
        const structureKey = `${state === 'off'}|${this._isPaused()}|${wsNames}`;
        if (!this._widgets || (structureKey !== this._lastStructureKey && (!this._menu?.isOpen || force))) {
            this._lastStructureKey = structureKey;
            this._buildMenu();
        }
        this._updateMenuInPlace();
    }

    _drawWave(area) {
        const cr = area.get_context();
        try {
            const [width, height] = area.get_surface_size();
            const state = this._state();
            const level = Math.max(0, Math.min(100, Number(this._status.level || 0)));
            const color = COLORS[state] || COLORS.off;
            const bars = 6;
            const gap = 2;
            const barWidth = Math.max(2, (width - gap * (bars - 1)) / bars);
            const alive = state === 'hearing' || state === 'listening' ||
                state === 'thinking' || state === 'acting' || state === 'starting';

            for (let i = 0; i < bars; i++) {
                const phase = Math.sin(this._phase + i * 0.95) * 0.5 + 0.5;
                const energy = alive ? level / 100 : 0.12;
                const factor = state === 'hearing'
                    ? Math.max(0.20, Math.min(1.0, 0.24 + energy * 0.85 * phase + phase * 0.16))
                    : Math.max(0.16, Math.min(0.62, 0.18 + energy * 0.52 * phase));
                const barHeight = Math.max(2, height * factor);
                const x = i * (barWidth + gap);
                cr.setSourceRGBA(color[0], color[1], color[2], alive ? 0.92 : 0.42);
                cr.rectangle(x, (height - barHeight) / 2, barWidth, barHeight);
                cr.fill();
            }
        } finally {
            cr.$dispose();
        }
    }

    // ---- menu ------------------------------------------------------------
    _buildMenu() {
        if (!this._menu)
            return;
        this._menu.removeAll();
        const state = this._state();
        const paused = this._isPaused();
        const w = {};
        this._widgets = w;

        // Header
        const header = new PopupMenu.PopupBaseMenuItem({
            reactive: false,
            can_focus: false,
        });
        const headerBox = new St.BoxLayout({vertical: true, x_expand: true});
        w.headerTitle = new St.Label({style_class: 'khonshu-header-title'});
        w.headerSub = new St.Label({style_class: 'khonshu-header-sub'});
        headerBox.add_child(w.headerTitle);
        headerBox.add_child(w.headerSub);
        header.add_child(headerBox);
        this._menu.addMenuItem(header);

        w.heardItem = this._disabled('');
        w.replyItem = this._disabled('');
        this._separator();

        // Inline command bar (Ask / open terminal in <dir> / go to <dir>)
        const cmdItem = new PopupMenu.PopupBaseMenuItem({
            reactive: false,
            can_focus: false,
        });
        const entry = new St.Entry({
            hint_text: 'Tell Khonshu (e.g. open terminal in…)',
            can_focus: true,
            x_expand: true,
            style_class: 'khonshu-cmd-entry',
        });
        entry.clutter_text.connect('activate', () => {
            const text = entry.get_text().trim();
            if (!text)
                return;
            entry.set_text('');
            this._menu.close();
            this._run(['khonshu', 'say', text]);
        });
        cmdItem.add_child(entry);
        this._menu.addMenuItem(cmdItem);

        // Quick Jarvis actions
        this._action('🎙  Talk now  (push to talk)', ['khonshu', 'listen']);
        this._action('☾   Open modern dashboard', ['dashboard']);
        this._action('⌨  Open terminal', ['khonshu', 'say', 'open terminal']);
        this._separator();

        // All workstation tools as clean interactive submenus
        w.guardianSub = new PopupMenu.PopupSubMenuMenuItem('🛡  Guardian');
        this._subAction(w.guardianSub, 'Run security check now', ['guardian', 'check']);
        this._subAction(w.guardianSub, 'Open HTML report', ['guardian', 'report', '--html', '--open']);
        this._subAction(w.guardianSub, 'Trust current listeners', ['guardian', 'trust']);
        this._subAction(w.guardianSub, 'Open Guardian page', ['dashboard', '--page', 'guardian']);
        this._subAction(w.guardianSub, 'Panic mode (lock + mute)', ['guardian', 'panic']);
        this._menu.addMenuItem(w.guardianSub);

        w.netSub = new PopupMenu.PopupSubMenuMenuItem('🌐  Network');
        this._subAction(w.netSub, 'Open Network page', ['dashboard', '--page', 'network']);
        this._subAction(w.netSub, 'Top talkers (60m)', ['netlog', 'top', '--minutes', '60']);
        this._subAction(w.netSub, 'New endpoints (24h)', ['netlog', 'new', '--hours', '24']);
        this._menu.addMenuItem(w.netSub);

        w.honeySub = new PopupMenu.PopupSubMenuMenuItem('🍯  Honey');
        this._subAction(w.honeySub, 'Open Honey page', ['dashboard', '--page', 'honey']);
        this._subAction(w.honeySub, 'Test tripwire', ['honey', 'test']);
        this._subAction(w.honeySub, 'Re-plant decoys', ['honey', 'init', '--force']);
        this._menu.addMenuItem(w.honeySub);

        w.journalSub = new PopupMenu.PopupSubMenuMenuItem('📓  Journal');
        this._subAction(w.journalSub, 'Open Journal page', ['dashboard', '--page', 'journal']);
        this._subAction(w.journalSub, 'Build today’s report', ['journal', 'report']);
        this._subAction(w.journalSub, 'Standup summary', ['journal', 'standup']);
        this._subAction(w.journalSub, 'Capture screenshot', ['journal', 'shot']);
        this._menu.addMenuItem(w.journalSub);

        w.tmSub = new PopupMenu.PopupSubMenuMenuItem('⏳  Time Machine');
        this._subAction(w.tmSub, 'Open Time Machine page', ['dashboard', '--page', 'timemachine']);
        this._subAction(w.tmSub, 'Snapshot home / cwd', ['tm', 'snapshot', '--reason', 'panel']);
        this._menu.addMenuItem(w.tmSub);

        w.wsSub = new PopupMenu.PopupSubMenuMenuItem('▣   Workspaces');
        const wsNames = this._dash.workspaces?.names || {
            1: 'Comms', 2: 'Backend', 3: 'Web', 4: 'Security', 5: 'Media', 6: 'Scratch',
        };
        for (const key of Object.keys(wsNames).sort((a, b) => Number(a) - Number(b))) {
            this._subAction(w.wsSub, `${key}. ${wsNames[key]}`, ['workspace', 'go', String(key)]);
        }
        this._subAction(w.wsSub, 'Apply window rules', ['workspace', 'apply']);
        this._subAction(w.wsSub, 'Open Workspaces page', ['dashboard', '--page', 'workspaces']);
        this._menu.addMenuItem(w.wsSub);

        const devSub = new PopupMenu.PopupSubMenuMenuItem('🩺  Health & Rot Radar');
        this._subAction(devSub, 'Open Health page', ['dashboard', '--page', 'health']);
        this._subAction(devSub, 'Run health scan', ['heal']);
        this._subAction(devSub, 'Apply safe fixes', ['heal', '--fix']);
        this._subAction(devSub, 'Open Rot Radar', ['dashboard', '--page', 'rot']);
        this._menu.addMenuItem(devSub);

        w.svcItem = this._disabled('');
        this._separator();

        // Voice & service controls
        this._action('Voice & Mic settings', ['dashboard', '--page', 'khonshu']);
        this._action('Test Indian English voice', ['khonshu', 'test-tts']);
        if (paused)
            this._action('Resume listening', ['khonshu', 'resume']);
        else
            this._action('Pause listening for 5 minutes', ['khonshu', 'pause']);
        if (state === 'off') {
            this._action('Start listening service', ['khonshu', 'service', 'start']);
        } else {
            this._action('Restart listening service', ['khonshu', 'service', 'restart']);
            this._action('Stop listening service', ['khonshu', 'service', 'stop']);
        }

        this._separator();
        this._action('Settings & Models', ['dashboard', '--page', 'settings']);
        this._action('Open config folder', ['__open_dir__', CONF_DIR]);
        this._action('Read the manual', ['__open_file__', this._manualPath()]);
    }

    _updateMenuInPlace() {
        const w = this._widgets;
        if (!w)
            return;
        const state = this._state();
        const status = this._status || {};
        const dash = this._dash || {};

        w.headerTitle.set_text(`☾  Khonshu · ${LABELS[state] || state}`);
        w.headerTitle.set_style(`color: ${rgba(COLORS[state] || COLORS.off)};`);
        const cwdText = status.cwd ? ` · ${GLib.path_get_basename(status.cwd)}` : '';
        w.headerSub.set_text(
            state === 'off'
                ? 'Listener offline — click Start listening service below'
                : `Wake word: “Khonshu” · mic ${Number(status.level || 0)}%` +
                  `${status.follow_up_active ? ' · follow-up open' : ''}${cwdText}`);

        if (status.last_heard) {
            w.heardItem.visible = true;
            w.heardItem.label.set_text(`Heard: ${truncate(status.last_heard, 70)}`);
        } else {
            w.heardItem.visible = false;
        }
        if (status.last_reply) {
            w.replyItem.visible = true;
            w.replyItem.label.set_text(`Khonshu: ${truncate(status.last_reply, 70)}`);
        } else {
            w.replyItem.visible = false;
        }

        const guardian = dash.guardian || {};
        const network = dash.network || {};
        const honey = dash.honey || {};
        const journal = dash.journal || {};
        const tm = dash.timemachine || {};
        const services = dash.services || {};
        const active = Object.values(services).filter(v => v === 'active').length;
        const total = Object.keys(services).length;

        w.guardianSub.label.set_text(
            `🛡  Guardian · ${guardian.score ?? '—'}/100 ${guardian.level || ''}`);
        w.netSub.label.set_text(
            `🌐  Network · ${network.active ?? '—'} active · ${clock(network.last_sample)}`);
        w.honeySub.label.set_text(
            `🍯  Honey · ${honey.events_24h ?? '—'} in 24h`);
        w.journalSub.label.set_text(
            `📓  Journal · ${journal.commands ?? '—'} cmds (${journal.failed ?? '—'} failed)`);
        w.tmSub.label.set_text(
            `⏳  Time Machine · ${tm.snapshots_total ?? '—'} snapshots`);
        w.svcItem.label.set_text(
            `⚙   Services · ${total ? `${active}/${total} active` : 'not reported'}`);
    }

    _manualPath() {
        let target = WS_BIN;
        try {
            const link = GLib.file_read_link(WS_BIN);
            if (link)
                target = GLib.canonicalize_filename(
                    link, GLib.path_get_dirname(WS_BIN));
        } catch (e) {
            // not a symlink
        }
        const repo = GLib.path_get_dirname(GLib.path_get_dirname(target));
        return GLib.build_filenamev([repo, 'MANUAL.md']);
    }

    _disabled(text) {
        const item = new PopupMenu.PopupMenuItem(text);
        item.setSensitive(false);
        this._menu.addMenuItem(item);
        return item;
    }

    _separator() {
        this._menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
    }

    _action(text, args) {
        const item = new PopupMenu.PopupMenuItem(text);
        item.connect('activate', () => this._run(args));
        this._menu.addMenuItem(item);
        return item;
    }

    _subAction(submenu, text, args) {
        const item = new PopupMenu.PopupMenuItem(text);
        item.connect('activate', () => this._run(args));
        submenu.menu.addMenuItem(item);
        return item;
    }

    _run(args) {
        if (args[0] === '__open_dir__' || args[0] === '__open_file__') {
            try {
                Gio.AppInfo.launch_default_for_uri(
                    Gio.File.new_for_path(args[1]).get_uri(), null);
            } catch (e) {
                logError(e, 'khonshu: cannot open file');
            }
            return;
        }
        const bin = GLib.file_test(WS_BIN, GLib.FileTest.EXISTS) ? WS_BIN : 'ws';
        try {
            Gio.Subprocess.new(
                [bin, ...args],
                Gio.SubprocessFlags.STDOUT_SILENCE |
                Gio.SubprocessFlags.STDERR_SILENCE);
        } catch (e) {
            logError(e, 'khonshu: cannot spawn ws');
            Main.notify('Khonshu', 'Could not start the workstation command.');
        }
    }
}
