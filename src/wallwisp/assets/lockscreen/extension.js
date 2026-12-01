/* Wallwisp Lock Screen: plays Wallwisp's video wallpaper on the GNOME lock screen. */
'use strict';

const { Clutter, Gio, GLib, Meta, Shell, St } = imports.gi;
const Main = imports.ui.main;

const PLAYER_ID = 'io.github.adwaidsuresh123.Wallwisp.player';
const PLAYER_PATH = '/io/github/adwaidsuresh123/Wallwisp/player';
const PLAYER_INTERFACE = 'io.github.adwaidsuresh123.wallwisp.player';
// Offscreen player windows playing a separate lock-screen video are titled "wallwisp-lock@X,Y",
// X,Y being their monitor's origin in device pixels.
const LOCK_TITLE = 'wallwisp-lock@';
const FADE_IN_MS = 400;

function isPlayer(win) {
    return win.get_gtk_application_id() === PLAYER_ID &&
        win.get_window_type() === Meta.WindowType.DESKTOP;
}

/** Live copies of the player windows in one unlock dialog, above GNOME's blurred background. */
class LockVideo {
    constructor(dialog) {
        this._dialog = dialog;
        this._still = false; // password prompt showing: hold the frame and blur it
        this._screenOff = false;
        this._sent = null;
        this._shown = false;
        this._layer = new Clutter.Actor({ opacity: 0 });
        dialog.insert_child_above(this._layer, dialog._backgroundGroup);

        dialog._adjustment.connectObject('notify::value', () => this._sync(), this._layer);
        Main.layoutManager.connectObject('monitors-changed', () => this._rebuild(), this._layer);
        global.display.connectObject('window-created', (display, win) => {
            if (isPlayer(win))
                GLib.idle_add(GLib.PRIORITY_DEFAULT, () => this._onPlayerWindow());
        }, this._layer);
        global.backend.get_monitor_manager().connectObject('power-save-mode-changed',
            () => this._syncPower(), this._layer);
        // The player signals once a new lock-screen video shows its first frame.
        const readyId = Gio.DBus.session.signal_subscribe(PLAYER_ID, PLAYER_INTERFACE,
            'lock_ready', PLAYER_PATH, null, Gio.DBusSignalFlags.NONE, () => this._show());
        this._layer.connect('destroy', () => {
            Gio.DBus.session.signal_unsubscribe(readyId);
            this._layer = null;
            this._call('unlocked');
        });

        this._rebuild();
        this._syncPower();
    }

    /** Player window actors by monitor index: the offscreen lock-screen ones if any, else the desktop ones. */
    _sources() {
        const lock = new Map(), desktop = new Map();
        for (const actor of global.get_window_actors()) {
            const win = actor.meta_window;
            if (!isPlayer(win))
                continue;
            const title = win.get_title() ?? '';
            if (!title.startsWith(LOCK_TITLE)) {
                desktop.set(win.get_monitor(), actor);
                continue;
            }
            const [x, y] = title.slice(LOCK_TITLE.length).split(',').map(Number);
            const index = Main.layoutManager.monitors.findIndex(m => m.x === x && m.y === y);
            if (index >= 0)
                lock.set(index, actor);
        }
        return lock.size ? lock : desktop;
    }

    _rebuild() {
        const views = [];
        for (const [index, source] of this._sources()) {
            const monitor = Main.layoutManager.monitors[index];
            if (!monitor)
                continue;
            const { x, y, width, height } = monitor;
            const view = new St.Widget({ x, y, width, height });
            view.add_effect_with_name('blur', new Shell.BlurEffect());
            view.add_child(new Clutter.Clone({ source, width, height }));
            views.push(view);
        }
        if (!views.length && this._layer.get_n_children())
            return; // monitors reconnecting (e.g. waking up): keep the copies until they are back
        this._layer.destroy_all_children();
        views.forEach(view => this._layer.add_child(view));
        this._sync();
    }

    _onPlayerWindow() {
        if (this._layer)
            this._rebuild();
        return GLib.SOURCE_REMOVE;
    }

    /** Follow the clock (0) to password prompt (1) transition: clear video, then a blurred still. */
    _sync() {
        const progress = this._dialog._adjustment.value;
        // Ends at the blur GNOME puts on its own lock-screen background.
        const gnome = this._dialog._backgroundGroup.get_first_child()?.get_effect('blur');
        for (const view of this._layer) {
            const blur = view.get_effect('blur');
            blur.enabled = progress > 0 && !!gnome;
            if (gnome) {
                blur.set({
                    brightness: 1 - (1 - gnome.brightness) * progress,
                    sigma: Math.round(gnome.sigma * progress),
                });
            }
        }
        const still = progress > 0;
        if (still !== this._still) {
            this._still = still;
            this._update();
        }
    }

    _syncPower() {
        Gio.DBus.session.call('org.gnome.Mutter.DisplayConfig', '/org/gnome/Mutter/DisplayConfig',
            'org.freedesktop.DBus.Properties', 'Get',
            new GLib.Variant('(ss)', ['org.gnome.Mutter.DisplayConfig', 'PowerSaveMode']),
            new GLib.VariantType('(v)'), Gio.DBusCallFlags.NONE, -1, null, (conn, res) => {
                try {
                    this._screenOff = conn.call_finish(res).recursiveUnpack()[0] !== 0;
                } catch (e) {
                    this._screenOff = false;
                }
                if (!this._layer)
                    return;
                if (this._screenOff && this._shown) { // animations stall while the screen is off
                    this._layer.remove_all_transitions();
                    this._layer.opacity = 255;
                }
                this._update();
            });
    }

    _update() {
        this._call(this._screenOff ? 'off' : this._still ? 'still' : 'play');
    }

    _call(state) {
        if (state === this._sent)
            return;
        this._sent = state;
        Gio.DBus.session.call(PLAYER_ID, PLAYER_PATH, PLAYER_INTERFACE, 'lock_screen',
            new GLib.Variant('(s)', [state]), new GLib.VariantType('(b)'),
            Gio.DBusCallFlags.NO_AUTO_START, -1, null, (conn, res) => {
                let ready = true;
                try {
                    [ready] = conn.call_finish(res).deepUnpack();
                } catch (e) {
                    // Not a video player: show its windows as they are.
                }
                if (state === 'play' && ready)
                    this._show();
            });
    }

    _show() {
        if (!this._layer || this._shown)
            return;
        this._shown = true;
        this._rebuild();
        if (this._screenOff) {
            this._layer.opacity = 255;
            return;
        }
        this._layer.ease({
            opacity: 255,
            duration: FADE_IN_MS,
            mode: Clutter.AnimationMode.EASE_OUT_QUAD,
        });
    }

    destroy() {
        this._layer?.destroy();
    }
}

class Extension {
    enable() {
        const extension = this;
        const shield = Main.screenShield;
        // Attach to each unlock dialog as soon as it exists, before the lock screen animates in.
        shield._ensureUnlockDialog = function (...args) {
            const ok = Object.getPrototypeOf(this)._ensureUnlockDialog.apply(this, args);
            if (ok)
                extension._attach(this._dialog);
            return ok;
        };
        if (shield._dialog)
            this._attach(shield._dialog);
    }

    _attach(dialog) {
        if (this._dialog === dialog)
            return;
        this._lockVideo?.destroy();
        this._dialog = dialog;
        this._lockVideo = new LockVideo(dialog);
        dialog.connect('destroy', () => {
            if (this._dialog === dialog)
                this._dialog = this._lockVideo = null;
        });
    }

    disable() {
        delete Main.screenShield._ensureUnlockDialog;
        this._lockVideo?.destroy();
        this._dialog = this._lockVideo = null;
    }
}

function init() {
    return new Extension();
}
