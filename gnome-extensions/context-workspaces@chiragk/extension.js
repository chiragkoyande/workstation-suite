// Context Workspaces — named desktops and automatic window routing.
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import St from 'gi://St';
import Clutter from 'gi://Clutter';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const HOME = GLib.get_home_dir();
const CONFIG_PATH = GLib.build_filenamev(
    [HOME, '.config', 'workstation-suite', 'workspaces.json']);
const OBJECT_PATH = '/org/chiragk/Workspaces';

const DBUS_XML = `<node>
  <interface name="org.chiragk.Workspaces">
    <method name="Activate">
      <arg type="u" direction="in"/>
      <arg type="s" direction="out"/>
    </method>
    <method name="ApplyRules">
      <arg type="s" direction="out"/>
    </method>
    <method name="Reload">
      <arg type="s" direction="out"/>
    </method>
    <method name="Status">
      <arg type="s" direction="out"/>
    </method>
    <method name="List">
      <arg type="s" direction="out"/>
    </method>
  </interface>
</node>`;

export default class ContextWorkspacesExtension extends Extension {
    enable() {
        this._cfg = {names: {}, rules: [], show_panel_label: true};
        this._lastConfigText = null;
        this._lastCount = -1;
        this._lastActive = -1;
        this._timers = new Set();
        this._dbus = null;

        this._indicator = new PanelMenu.Button(0.0, 'Context Workspaces', false);
        this._label = new St.Label({
            text: '▣ Workspaces',
            y_align: Clutter.ActorAlign.CENTER,
        });
        this._indicator.add_child(this._label);
        this._menu = this._indicator.menu;
        this._loadConfig(true);

        Main.panel.addToStatusArea('context-workspaces', this._indicator, 1, 'right');

        this._windowCreatedId = global.display.connect(
            'window-created', (_display, win) => this._onWindowCreated(win));
        this._activeChangedId = global.workspace_manager.connect(
            'active-workspace-changed', () => this._onWorkspaceChanged());

        try {
            this._dbus = Gio.DBusExportedObject.wrapJSObject(DBUS_XML, this);
            this._dbus.export(Gio.DBus.session, OBJECT_PATH);
        } catch (e) {
            logError(e, 'context-workspaces: cannot export D-Bus');
            this._dbus = null;
        }

        this._pollId = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, 5, () => {
            this._tick();
            return GLib.SOURCE_CONTINUE;
        });
    }

    disable() {
        if (this._pollId) {
            GLib.source_remove(this._pollId);
            this._pollId = 0;
        }
        for (const id of this._timers)
            GLib.source_remove(id);
        this._timers.clear();
        if (this._windowCreatedId) {
            global.display.disconnect(this._windowCreatedId);
            this._windowCreatedId = 0;
        }
        if (this._activeChangedId) {
            global.workspace_manager.disconnect(this._activeChangedId);
            this._activeChangedId = 0;
        }
        if (this._dbus) {
            this._dbus.unexport();
            this._dbus = null;
        }
        this._indicator?.destroy();
        this._indicator = null;
        this._menu = null;
        this._label = null;
    }

    // ---- D-Bus API -------------------------------------------------------
    Activate(index) {
        const target = Number(index);
        const count = global.workspace_manager.get_n_workspaces();
        if (!Number.isInteger(target) || target < 0 || target >= count)
            return `no workspace ${target + 1}`;
        const workspace = global.workspace_manager.get_workspace_by_index(target);
        workspace.activate(global.get_current_time());
        return 'ok';
    }

    ApplyRules() {
        let moved = 0;
        for (const win of global.display.list_all_windows()) {
            if (this._applyToWindow(win))
                moved++;
        }
        return `moved ${moved} window(s)`;
    }

    Reload() {
        this._loadConfig(true);
        return 'ok';
    }

    Status() {
        return String(global.workspace_manager.get_active_workspace_index() + 1);
    }

    List() {
        return JSON.stringify(this._cfg.names);
    }

    // ---- config + UI -----------------------------------------------------
    _loadConfig(force) {
        let text = '';
        try {
            const [ok, contents] = GLib.file_get_contents(CONFIG_PATH);
            if (ok)
                text = new TextDecoder().decode(contents);
        } catch (e) {
            text = '';
        }
        if (!force && text === this._lastConfigText)
            return false;
        this._lastConfigText = text;

        let data = {};
        try {
            data = text ? JSON.parse(text) : {};
        } catch (e) {
            logError(e, 'context-workspaces: invalid workspaces.json');
            data = {};
        }
        this._cfg = {
            names: (data.names && typeof data.names === 'object') ? data.names : {},
            rules: Array.isArray(data.rules) ? data.rules : [],
            show_panel_label: data.show_panel_label !== false,
        };
        this._buildMenu();
        this._updateLabel();
        return true;
    }

    _buildMenu() {
        if (!this._menu)
            return;
        this._menu.removeAll();
        const manager = global.workspace_manager;
        const count = manager.get_n_workspaces();
        const active = manager.get_active_workspace_index();

        for (let i = 0; i < count; i++) {
            const name = this._cfg.names[String(i + 1)] || `Workspace ${i + 1}`;
            const prefix = i === active ? '● ' : '   ';
            const item = new PopupMenu.PopupMenuItem(`${prefix}${i + 1}. ${name}`);
            item.connect('activate', () => this.Activate(i));
            this._menu.addMenuItem(item);
        }
        this._menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        const apply = new PopupMenu.PopupMenuItem('Apply window rules now');
        apply.connect('activate', () => {
            const result = this.ApplyRules();
            Main.notify('Context Workspaces', result);
        });
        this._menu.addMenuItem(apply);
        const reload = new PopupMenu.PopupMenuItem('Reload workspaces.json');
        reload.connect('activate', () => this.Reload());
        this._menu.addMenuItem(reload);
        this._menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        const edit = new PopupMenu.PopupMenuItem('Edit workspace names…');
        edit.connect('activate', () => {
            try {
                Gio.AppInfo.launch_default_for_uri(`file://${CONFIG_PATH}`, null);
            } catch (e) {
                logError(e, 'context-workspaces: cannot open config');
            }
        });
        this._menu.addMenuItem(edit);

        this._lastCount = count;
        this._lastActive = active;
    }

    _updateLabel() {
        if (!this._label)
            return;
        const active = global.workspace_manager.get_active_workspace_index();
        const name = this._cfg.names[String(active + 1)] || `Workspace ${active + 1}`;
        if (this._cfg.show_panel_label) {
            const short = name.length > 22 ? `${name.slice(0, 21)}…` : name;
            this._label.set_text(`▣ ${short}`);
        } else {
            this._label.set_text(`▣ ${active + 1}`);
        }
    }

    _onWorkspaceChanged() {
        this._updateLabel();
        const active = global.workspace_manager.get_active_workspace_index();
        if (active !== this._lastActive) {
            this._lastActive = active;
            this._buildMenu();
        }
    }

    _tick() {
        this._loadConfig(false);
        const manager = global.workspace_manager;
        const count = manager.get_n_workspaces();
        const active = manager.get_active_workspace_index();
        if (count !== this._lastCount || active !== this._lastActive)
            this._buildMenu();
    }

    // ---- window routing --------------------------------------------------
    _onWindowCreated(win) {
        if (!this._cfg.rules.length)
            return;
        // WM_CLASS and title are often set a moment after the signal.
        this._schedule(win, 400);
        this._schedule(win, 1600);
    }

    _schedule(win, delayMs) {
        const id = GLib.timeout_add(GLib.PRIORITY_DEFAULT, delayMs, () => {
            this._timers.delete(id);
            this._applyToWindow(win);
            return GLib.SOURCE_REMOVE;
        });
        this._timers.add(id);
    }

    _matches(rule, win) {
        const cls = (win.get_wm_class() || '').toLowerCase();
        const title = (win.get_title() || '').toLowerCase();
        const ruleClass = String(rule.class || '').toLowerCase();
        const ruleTitle = String(rule.title || '').toLowerCase();
        if (!ruleClass && !ruleTitle)
            return false;
        if (ruleClass) {
            try {
                if (!new RegExp(ruleClass).test(cls))
                    return false;
            } catch (e) {
                if (!cls.includes(ruleClass))
                    return false;
            }
        }
        if (ruleTitle) {
            try {
                if (!new RegExp(ruleTitle).test(title))
                    return false;
            } catch (e) {
                if (!title.includes(ruleTitle))
                    return false;
            }
        }
        return true;
    }

    _applyToWindow(win) {
        if (!win)
            return false;
        try {
            if (win.get_window_type() !== Meta.WindowType.NORMAL)
                return false;
            if (win.get_transient_for())
                return false;
            if (win.is_on_all_workspaces())
                return false;
            for (const rule of this._cfg.rules) {
                const target = Number(rule.workspace);
                if (!Number.isInteger(target) || target < 1)
                    continue;
                if (!this._matches(rule, win))
                    continue;
                const index = target - 1;
                const manager = global.workspace_manager;
                if (index >= manager.get_n_workspaces())
                    return false;
                const workspace = manager.get_workspace_by_index(index);
                const current = win.get_workspace();
                if (current && current.index() === index)
                    return false;
                win.change_workspace(workspace);
                return true;
            }
        } catch (e) {
            logError(e, 'context-workspaces: window routing failed');
        }
        return false;
    }
}
