/*
 * LF82R3 Knob Controller - Quick Settings toggle.
 *
 * Control:  `systemctl --user start|stop knob-controller.service`
 *           (async subprocess; waits for the job to finish).
 * State:    live, from the systemd user manager over D-Bus
 *           (Unit.ActiveState / SubState, Service.StatusText), so crashes,
 *           auto-restarts and external `systemctl` calls are reflected.
 *           StatusText is published by listener.py via sd_notify and shows
 *           e.g. "Active" or "Keyboard disconnected" as the subtitle.
 *
 * disable() intentionally does NOT stop the service: GNOME Shell disables
 * extensions on every screen lock, and the controller must keep running
 * across lock/unlock.  The service has its own lifecycle (graphical session).
 */

import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import GObject from 'gi://GObject';

import {Extension} from
    'resource:///org/gnome/shell/extensions/extension.js';

import * as Main from
    'resource:///org/gnome/shell/ui/main.js';

import * as QuickSettings from
    'resource:///org/gnome/shell/ui/quickSettings.js';

const SERVICE = 'knob-controller.service';

const SYSTEMD_BUS = 'org.freedesktop.systemd1';
const SYSTEMD_PATH = '/org/freedesktop/systemd1';
const MANAGER_IFACE = 'org.freedesktop.systemd1.Manager';
const UNIT_IFACE = 'org.freedesktop.systemd1.Unit';
const SERVICE_IFACE = 'org.freedesktop.systemd1.Service';

// ActiveStates in which the controller is (or is about to be) running.
const ON_STATES = new Set(['active', 'activating', 'reloading', 'refreshing']);

function isCancelled(error) {
    return error instanceof GLib.Error &&
        error.matches(Gio.IOErrorEnum, Gio.IOErrorEnum.CANCELLED);
}

const KnobToggle = GObject.registerClass(
class KnobToggle extends QuickSettings.QuickToggle {
    constructor() {
        super({
            title: 'Keyboard Knob',
            subtitle: 'Checking…',
            iconName: 'input-keyboard-symbolic',
            toggleMode: true,
        });

        this.checked = false;

        this._cancellable = new Gio.Cancellable();
        this._unitProxy = null;
        this._serviceProxy = null;
        this._proxySignals = [];
        // Rapid clicks: only the newest request's outcome matters, and the
        // toggle is not overwritten from systemd state while any is running.
        this._requestSerial = 0;
        this._pendingRequests = 0;

        this.connect('clicked', () => this._requestState(this.checked));
        this.connect('destroy', () => this._onDestroy());

        this._watchService();
    }

    // -- systemd state monitoring ------------------------------------------

    _watchService() {
        const bus = Gio.DBus.session;

        // systemd only broadcasts PropertiesChanged on the user bus when at
        // least one client is subscribed.  "Already subscribed" is harmless.
        bus.call(SYSTEMD_BUS, SYSTEMD_PATH, MANAGER_IFACE, 'Subscribe',
            null, null, Gio.DBusCallFlags.NONE, -1, this._cancellable,
            (conn, res) => {
                try {
                    conn.call_finish(res);
                } catch (_error) {
                    // AlreadySubscribed / cancelled: nothing to do.
                }
            });

        bus.call(SYSTEMD_BUS, SYSTEMD_PATH, MANAGER_IFACE, 'LoadUnit',
            new GLib.Variant('(s)', [SERVICE]), new GLib.VariantType('(o)'),
            Gio.DBusCallFlags.NONE, -1, this._cancellable,
            (conn, res) => {
                let path;
                try {
                    [path] = conn.call_finish(res).deepUnpack();
                } catch (error) {
                    if (!isCancelled(error)) {
                        console.error(`Knob Controller: LoadUnit: ${error.message}`);
                        this.subtitle = 'systemd not reachable';
                    }
                    return;
                }
                this._makeProxy(path, UNIT_IFACE, p => (this._unitProxy = p));
                this._makeProxy(path, SERVICE_IFACE, p => (this._serviceProxy = p));
            });
    }

    _makeProxy(path, iface, store) {
        Gio.DBusProxy.new(Gio.DBus.session,
            Gio.DBusProxyFlags.GET_INVALIDATED_PROPERTIES |
            Gio.DBusProxyFlags.DO_NOT_AUTO_START,
            null, SYSTEMD_BUS, path, iface, this._cancellable,
            (_source, res) => {
                let proxy;
                try {
                    proxy = Gio.DBusProxy.new_finish(res);
                } catch (error) {
                    if (!isCancelled(error))
                        console.error(`Knob Controller: proxy ${iface}: ${error.message}`);
                    return;
                }
                if (this._cancellable.is_cancelled())
                    return;
                store(proxy);
                const id = proxy.connect('g-properties-changed', () => this._sync());
                this._proxySignals.push([proxy, id]);
                this._sync();
            });
    }

    _property(proxy, name) {
        const value = proxy?.get_cached_property(name);
        return value ? value.unpack() : '';
    }

    _sync() {
        if (this._pendingRequests > 0 || !this._unitProxy)
            return;

        const loadState = this._property(this._unitProxy, 'LoadState');
        const active = this._property(this._unitProxy, 'ActiveState');
        const sub = this._property(this._unitProxy, 'SubState');
        const status = this._property(this._serviceProxy, 'StatusText');

        if (loadState && loadState !== 'loaded') {
            this.checked = false;
            this.subtitle = 'Service not installed';
            return;
        }

        this.checked = ON_STATES.has(active);

        switch (active) {
        case 'active':
            // e.g. "Active", "Keyboard disconnected", "Knob interface unavailable"
            this.subtitle = status || 'Controller enabled';
            break;
        case 'activating':
            this.subtitle = sub === 'auto-restart'
                ? 'Restarting after error…' : 'Starting…';
            break;
        case 'deactivating':
            this.subtitle = 'Stopping…';
            break;
        case 'failed':
            this.subtitle = 'Failed – see journal';
            break;
        default:
            this.subtitle = 'Controller disabled';
        }
    }

    // -- user requests -------------------------------------------------------

    _requestState(enable) {
        const serial = ++this._requestSerial;
        const action = enable ? 'start' : 'stop';

        let proc;
        try {
            proc = Gio.Subprocess.new(
                ['systemctl', '--user', action, SERVICE],
                Gio.SubprocessFlags.STDOUT_SILENCE |
                Gio.SubprocessFlags.STDERR_PIPE);
        } catch (error) {
            console.error(`Knob Controller: ${error.message}`);
            this.checked = !enable;
            this.subtitle = 'Could not launch systemctl';
            return;
        }

        this._pendingRequests++;
        this.subtitle = enable ? 'Starting…' : 'Stopping…';

        proc.communicate_utf8_async(null, this._cancellable, (p, res) => {
            let stderr = '';
            try {
                [, , stderr] = p.communicate_utf8_finish(res);
            } catch (error) {
                if (isCancelled(error))
                    return; // toggle destroyed
                stderr = error.message;
            }

            this._pendingRequests--;
            const superseded = serial !== this._requestSerial;

            // A superseded request (e.g. "start" canceled by a later "stop")
            // fails by design; don't report it.
            if (!p.get_successful() && !superseded) {
                console.error(`Knob Controller: systemctl ${action}: ${stderr?.trim()}`);
                if (!this._unitProxy) {
                    this.checked = !enable;
                    this.subtitle = `Could not ${action} controller`;
                    return;
                }
            }
            this._sync();
        });
    }

    _onDestroy() {
        this._cancellable.cancel();
        for (const [proxy, id] of this._proxySignals)
            proxy.disconnect(id);
        this._proxySignals = [];
        this._unitProxy = null;
        this._serviceProxy = null;
    }
});

export default class KnobControllerExtension extends Extension {
    enable() {
        // Defensive: never build a second indicator / tile.
        this._destroyIndicator();

        this._indicator = new QuickSettings.SystemIndicator();
        this._toggle = new KnobToggle();
        this._indicator.quickSettingsItems.push(this._toggle);

        Main.panel.statusArea.quickSettings.addExternalIndicator(
            this._indicator
        );
    }

    disable() {
        // Not stopping the service on purpose: disable() also runs on screen
        // lock.  Use the toggle (or systemctl) to stop the controller.
        this._destroyIndicator();
    }

    _destroyIndicator() {
        if (this._indicator) {
            // Destroy every Quick Settings item explicitly before the
            // indicator; otherwise reloads leave duplicate tiles behind.
            for (const item of this._indicator.quickSettingsItems)
                item.destroy();

            this._indicator.quickSettingsItems = [];
            this._indicator.destroy();
            this._indicator = null;
            this._toggle = null;
        }
    }
}
