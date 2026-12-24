import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

const name = 'org.gnome.Shell.Extensions.StarDiveStop1';
const iface = `<node>
    <interface name="${name}">
        <method name="Arm"><arg type="s" direction="out" name="trigger"/></method>
        <signal name="Stop"/>
        <signal name="Closed"/>
    </interface>
</node>`;
const path = '/org/gnome/Shell/Extensions/StarDiveStop1';
const key = '<Control><Super>Escape';

export default class StopStarDive extends Extension {
    enable() {
        this._api = Gio.DBusExportedObject.wrapJSObject(iface, this);
        this._api.export(Gio.DBus.session, path);
    }

    ArmAsync(_args, invocation) {
        if (this._action) {
            invocation.return_dbus_error('org.gnome.Shell.Extensions.StarDiveStop1.Busy',
                'Another session already owns the emergency shortcut');
            return;
        }
        try {
            const id = global.display.grab_accelerator(key, Meta.KeyBindingFlags.NONE);
            if (id === Meta.KeyBindingAction.NONE)
                throw new Error('Shortcut unavailable');
            this._action = id;
            this._owner = invocation.get_sender();
            Main.wm.allowKeybinding(Meta.external_binding_name_for_action(id), Shell.ActionMode.ALL);
            this._listener = global.display.connect('accelerator-activated', (_display, action) => {
                if (action === id)
                    this._release('Stop');
            });
            this._watch = Gio.bus_watch_name_on_connection(Gio.DBus.session,
                this._owner, Gio.BusNameWatcherFlags.NONE, null, () => {
                    if (this._action === id)
                        this._release();
                });
            invocation.return_value(new GLib.Variant('(s)', [key]));
        } catch (error) {
            this._release();
            invocation.return_dbus_error('org.gnome.Shell.Extensions.StarDiveStop1.Unavailable', error.message);
        }
    }

    _release(signal = null) {
        if (!this._action)
            return;
        try {
            // Only the session that acquired this shortcut receives its signal.
            if (signal)
                Gio.DBus.session.emit_signal(this._owner, path, name, signal, null);
        } finally {
            if (this._watch)
                Gio.bus_unwatch_name(this._watch);
            if (this._listener)
                global.display.disconnect(this._listener);
            global.display.ungrab_accelerator(this._action);
            this._action = this._watch = this._listener = 0;
            this._owner = null;
        }
    }

    disable() {
        try {
            this._release('Closed');
        } finally {
            this._api.unexport();
            this._api = null;
        }
    }
}
