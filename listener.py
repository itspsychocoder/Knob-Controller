#!/usr/bin/python3
"""LF82R3 rotary-knob controller for GNOME (Wayland).

Behaviour
---------
* Rotate clockwise / counter-clockwise -> Alt+Tab / Alt+Shift+Tab.  The
  synthetic Left Alt stays pressed so the GNOME window switcher stays open
  while you keep rotating.
* Pause rotating (KNOB_SWITCHER_TIMEOUT, default 1 s) -> release Alt
  (activate the highlighted window).  Alt is never held for long, so typing
  right after using the knob is not turned into Alt+key shortcuts, even if
  the switcher was closed some other way (mouse click, Esc).
* Click the knob                         -> release Alt immediately.
* Physical Alt + rotate                  -> Ctrl+Right / Ctrl+Left (workspace).
* Pressing a physical Alt while the switcher is open releases the synthetic
  Alt first, so the two never fight.

Architecture
------------
* Only the "Consumer Control" interface of the LF82R3 is *grabbed*: its
  VOLUMEUP / VOLUMEDOWN / MUTE events are swallowed and translated.  The main
  keyboard interface is only *read* (never grabbed) to track physical Alt.
  Laptop keyboard and every other device are never opened at all.
* Interfaces are found through sysfs (USB ID + exact name, from the DEVICES
  list: USB cable 258a:010c and 2.4 GHz dongle 3554:fa09) and then confirmed
  by capabilities.  No /dev/input/eventN path is hard-coded.  Two interfaces
  share the main keyboard name; the one that has KEY_LEFTALT/KEY_RIGHTALT is
  used.  If several connections are present at once (dongle plugged in while
  the cable is used), every knob interface is grabbed.
* Hot-plug: the process never exits because the keyboard is missing.  It
  waits, re-scanning when udev reports a change (if python3-pyudev is
  installed) or every RESCAN_INTERVAL seconds otherwise (cheap sysfs
  reads, no device is opened unless it matches).  A read error
  (ENODEV on unplug, EBADF, ...) detaches only that interface.  Knob and
  keyboard interfaces are attached independently, so partial availability
  works (knob without Alt tracking degrades to window switching only).
* Safety: every synthetic key press is tracked and released on switcher
  close, knob detach, idle auto-commit, SIGTERM/SIGINT/SIGHUP, and on any
  exception.  When the process exits the kernel also drops the grab, so
  the knob controls the volume again.
* systemd: Type=notify.  READY=1 is sent once /dev/uinput is open, and a
  short STATUS= line ("Active", "Keyboard disconnected", ...) is published
  for `systemctl status` and the Quick Settings toggle.

Environment
-----------
KNOB_SWITCHER_TIMEOUT  seconds without rotation after which the open window
                       switcher is committed (Alt released).  Default 1.
                       0 disables (Alt held until click - not recommended:
                       typing meanwhile becomes Alt+key).
KNOB_DEBUG             set to 1 for per-event debug logging.
"""

import errno
import logging
import os
import select
import signal
import socket
import sys
import time

from evdev import InputDevice, UInput, UInputError, ecodes

try:  # Optional: instant hot-plug notifications.  Falls back to polling.
    import pyudev
except ImportError:  # pragma: no cover - depends on the system
    pyudev = None


log = logging.getLogger("knob-controller")

# --------------------------------------------------------------------------
# Configuration: ADAPT THIS BLOCK FOR ANOTHER KEYBOARD
# (see "Using a different keyboard" in README.md; find the values with
#  `python3 identify.py`).  Also add the IDs to udev/70-lf82r3-knob.rules.
# --------------------------------------------------------------------------

# One entry per way the keyboard can be connected (cable, 2.4 GHz dongle, ...).
# Each one is used automatically when it is present; several at once is fine.
#   vendor, product: USB ID (lsusb shows "ID 258a:010c")
#   knob:     exact name of the interface the knob sends its events on.  It
#             is GRABBED: its events no longer reach the desktop while the
#             service runs.
#   keyboard: exact name of the interface that sends the Alt keys.  Only
#             read, never grabbed.  If several interfaces share this name,
#             the ones that have Alt keys are used.
DEVICES = [
    dict(label="LF82R3 USB cable", vendor=0x258A, product=0x010C,
         knob="BY Tech Gaming Keyboard Consumer Control",
         keyboard="BY Tech Gaming Keyboard"),
    dict(label="LF82R3 2.4 GHz dongle", vendor=0x3554, product=0xFA09,
         knob="CX 2.4G Wireless Receiver Consumer Control",
         keyboard="CX 2.4G Wireless Receiver"),
]

# Key codes the knob sends.
KNOB_CLOCKWISE = ecodes.KEY_VOLUMEUP
KNOB_COUNTERCLOCKWISE = ecodes.KEY_VOLUMEDOWN
KNOB_CLICK = ecodes.KEY_MUTE

# --------------------------------------------------------------------------

VIRTUAL_NAME = "Knob Controller virtual keyboard"

KNOB_NAMES = frozenset(d["knob"] for d in DEVICES)
KEYBOARD_NAMES = frozenset(d["keyboard"] for d in DEVICES)

ALT_KEYS = frozenset({ecodes.KEY_LEFTALT, ecodes.KEY_RIGHTALT})
KNOB_KEYS = frozenset({KNOB_CLOCKWISE, KNOB_COUNTERCLOCKWISE, KNOB_CLICK})

ROLE_KNOB = "knob"
ROLE_KEYBOARD = "keyboard"
REQUIRED_KEYS = {ROLE_KNOB: KNOB_KEYS, ROLE_KEYBOARD: ALT_KEYS}

SYSFS_INPUT = "/sys/class/input"
RESCAN_INTERVAL = 2.0          # seconds, only while an interface is missing
EXIT_CONFIG = 78               # EX_CONFIG: systemd will not restart on this


def _env_float(name, default):
    try:
        return max(0.0, float(os.environ.get(name, default)))
    except ValueError:
        return default


SWITCHER_TIMEOUT = _env_float("KNOB_SWITCHER_TIMEOUT", 1.0)


class Shutdown(Exception):
    """Raised from the signal handler to unwind into the cleanup code."""


# --------------------------------------------------------------------------
# systemd notification (sd_notify without a libsystemd dependency)
# --------------------------------------------------------------------------

def sd_notify(message):
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]
    try:
        with socket.socket(socket.AF_UNIX,
                           socket.SOCK_DGRAM | socket.SOCK_CLOEXEC) as sock:
            sock.sendto(message.encode(), address)
    except OSError as exc:
        log.debug("sd_notify failed: %s", exc)


# --------------------------------------------------------------------------
# Synthetic keyboard
# --------------------------------------------------------------------------

class SyntheticKeyboard:
    """Thin wrapper over UInput that remembers which keys it holds down."""

    def __init__(self, uinput):
        self._ui = uinput
        self.held = set()

    def press(self, code):
        self._ui.write(ecodes.EV_KEY, code, 1)
        self._ui.syn()
        self.held.add(code)

    def release(self, code):
        self._ui.write(ecodes.EV_KEY, code, 0)
        self._ui.syn()
        self.held.discard(code)

    def tap(self, code):
        self.press(code)
        self.release(code)

    def release_all(self):
        """Best-effort release of every key we hold.  Never raises."""
        for code in list(self.held):
            try:
                self.release(code)
            except OSError as exc:
                log.warning("Could not release %s: %s",
                            ecodes.KEY.get(code, code), exc)
        self.held.clear()

    def close(self):
        self.release_all()
        try:
            self._ui.close()
        except OSError:
            pass


# --------------------------------------------------------------------------
# Device discovery
# --------------------------------------------------------------------------

def _read_sysfs(path):
    try:
        with open(path) as fh:
            return fh.read().strip()
    except OSError:
        return None


def discover_interfaces():
    """Return [(role, devnode)] for configured interfaces now in sysfs.

    Only sysfs is read here; nothing is opened.  The role is a candidate and
    is confirmed by capabilities in Controller._open().
    """
    found = []
    try:
        entries = os.listdir(SYSFS_INPUT)
    except OSError:
        return found

    for entry in entries:
        if not entry.startswith("event"):
            continue
        base = os.path.join(SYSFS_INPUT, entry, "device")
        try:
            vendor = int(_read_sysfs(os.path.join(base, "id/vendor")) or "", 16)
            product = int(_read_sysfs(os.path.join(base, "id/product")) or "", 16)
        except ValueError:
            continue
        name = _read_sysfs(os.path.join(base, "name"))
        for profile in DEVICES:
            if (vendor, product) != (profile["vendor"], profile["product"]):
                continue
            if name == profile["knob"]:
                found.append((ROLE_KNOB, "/dev/input/" + entry))
            elif name == profile["keyboard"]:
                found.append((ROLE_KEYBOARD, "/dev/input/" + entry))
    return sorted(found)


def _node_identity(path):
    """Identity of a device node, changes when the node is re-created."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (path, st.st_rdev, st.st_ino, st.st_ctime_ns)


class UdevWatcher:
    """Optional pyudev monitor; its fd becomes readable on input hot-plug."""

    def __init__(self):
        self._monitor = None
        if pyudev is None:
            log.info("python3-pyudev not installed; re-scanning sysfs "
                     "every %.0fs", RESCAN_INTERVAL)
            return
        try:
            monitor = pyudev.Monitor.from_netlink(pyudev.Context())
            monitor.filter_by("input")
            monitor.start()
            self._monitor = monitor
        except Exception as exc:  # pragma: no cover - environment specific
            log.warning("udev monitor unavailable (%s); falling back to "
                        "polling", exc)

    def fileno(self):
        return self._monitor.fileno() if self._monitor else None

    def drain(self):
        """Consume pending udev events; True if something changed."""
        changed = False
        if not self._monitor:
            return changed
        while True:
            try:
                device = self._monitor.poll(timeout=0)
            except Exception:
                break
            if device is None:
                break
            changed = True
        return changed


# --------------------------------------------------------------------------
# Controller state machine
# --------------------------------------------------------------------------

class Controller:
    """Attaches/detaches LF82R3 interfaces and translates knob events.

    States of the window switcher:
      idle    - no synthetic key held.
      active  - synthetic Left Alt held; GNOME switcher is open.
    Transitions active -> idle: knob click, physical Alt pressed, knob
    interface detached, idle auto-commit, shutdown.
    """

    def __init__(self, keyboard, opener=InputDevice, discover=discover_interfaces,
                 clock=time.monotonic, switcher_timeout=SWITCHER_TIMEOUT):
        self.kb = keyboard
        self._opener = opener
        self._discover = discover
        self._clock = clock
        self._switcher_timeout = switcher_timeout

        self.knobs = {}                  # path -> grabbed knob InputDevice
        self.keyboards = {}              # path -> InputDevice (read only)
        self.alt_down = {}               # path -> set of physical Alt codes
        self.switcher_active = False
        self._switcher_deadline = None

        self._rejected = set()           # node identities that did not match
        self._warned = set()             # one-time warnings
        self._denied = set()             # paths we lacked permission for
        self._next_scan = 0.0
        self._status = None
        self._stopping = False
        # Without udev notifications, keep re-scanning even when complete so
        # a second connection (e.g. cable while the dongle is plugged in)
        # is grabbed too.  run() turns this off when pyudev is available.
        self.poll_always = True

    # -- state helpers -----------------------------------------------------

    @property
    def alt_held(self):
        return any(self.alt_down.values())

    @property
    def knob(self):
        """First attached knob (or None); convenience for status/tests."""
        return next(iter(self.knobs.values()), None)

    @property
    def complete(self):
        return bool(self.knobs) and bool(self.keyboards)

    def devices(self):
        return list(self.keyboards.items()) + list(self.knobs.items())

    def role_of(self, device):
        return (ROLE_KNOB if self.knobs.get(device.path) is device
                else ROLE_KEYBOARD)

    def _warn_once(self, key, msg, *args):
        if key not in self._warned:
            self._warned.add(key)
            log.warning(msg, *args)

    def update_status(self):
        if self._stopping:
            return
        if self.complete:
            status = "Active"
        elif self.knobs:
            status = "Active (Alt key not detected)"
        elif self._denied:
            status = "No permission: install the udev rule"
        elif self.keyboards:
            status = "Knob interface unavailable"
        else:
            status = "Keyboard disconnected"
        if status != self._status:
            self._status = status
            log.info("Status: %s", status)
            sd_notify("STATUS=" + status)

    # -- attach / detach ---------------------------------------------------

    def _open(self, role, path):
        """Open a candidate and confirm it by capabilities; None if not."""
        ident = _node_identity(path)
        if ident is None or ident in self._rejected:
            return None
        try:
            dev = self._opener(path)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EPERM):
                self._denied.add(path)
                # Usually a race with udev applying the knobctl group; retry
                # quietly, but tell the user once in case the rule is broken.
                self._warn_once(("perm", path),
                                "No permission for %s yet (udev rule / "
                                "knobctl group?); will retry", path)
            else:
                log.debug("open %s failed: %s", path, exc)
            return None

        try:
            keys = set(dev.capabilities().get(ecodes.EV_KEY, []))
            name = dev.name
        except OSError as exc:
            log.debug("probing %s failed: %s", path, exc)
            self._safe_close(dev)
            return None

        expected = KNOB_NAMES if role == ROLE_KNOB else KEYBOARD_NAMES
        if name not in expected or not REQUIRED_KEYS[role] <= keys:
            # e.g. the second "BY Tech Gaming Keyboard" without Alt keys.
            self._rejected.add(ident)
            self._safe_close(dev)
            return None
        return dev

    def scan(self):
        """Attach every configured interface that is present but not attached."""
        self._next_scan = self._clock() + RESCAN_INTERVAL
        attached_paths = {path for path, _ in self.devices()}
        self._denied.clear()

        for role, path in self._discover():
            if path in attached_paths:
                continue
            dev = self._open(role, path)
            if dev is None:
                continue
            if role == ROLE_KNOB:
                self._attach_knob(dev)
            else:
                self._attach_keyboard(dev)

        self.update_status()

    def _attach_knob(self, dev):
        try:
            dev.grab()
        except OSError as exc:
            # EBUSY: another program (or a stale instance) holds the grab.
            self._warn_once(("grab", dev.path, exc.errno),
                            "Cannot grab knob %s: %s; will retry",
                            dev.path, exc)
            self._safe_close(dev)
            return
        self._warned = {w for w in self._warned if w[1] != dev.path}
        self.knobs[dev.path] = dev
        log.info("Knob attached: %s (volume keys now captured)", dev.path)

    def _attach_keyboard(self, dev):
        # Seed Alt state so "Alt held before the service started / before
        # the keyboard was re-plugged" is honoured.
        try:
            active = set(dev.active_keys())
        except OSError:
            active = set()
        self.keyboards[dev.path] = dev
        self.alt_down[dev.path] = active & ALT_KEYS
        self._warned = {w for w in self._warned if w[1] != dev.path}
        log.info("Alt-key interface attached: %s", dev.path)

    def detach(self, dev, reason):
        if self.knobs.get(dev.path) is dev:
            # Releasing Alt first: never leave a modifier logically pressed.
            self.close_switcher("knob detached")
            del self.knobs[dev.path]
            try:
                dev.ungrab()
            except OSError:
                pass
            log.info("Knob detached: %s (%s)", dev.path, reason)
        elif self.keyboards.get(dev.path) is dev:
            del self.keyboards[dev.path]
            self.alt_down.pop(dev.path, None)
            log.info("Alt-key interface detached: %s (%s)", dev.path, reason)
        else:
            return
        self._safe_close(dev)
        self._next_scan = self._clock()   # look for a replacement promptly
        self.update_status()

    @staticmethod
    def _safe_close(dev):
        try:
            dev.close()
        except OSError:
            pass

    def detach_all(self, reason):
        for _, dev in self.devices():
            self.detach(dev, reason)

    def drop_invalid_fds(self):
        """After select() failed: detach devices whose fd is no longer valid."""
        for _, dev in self.devices():
            try:
                if dev.fd < 0:
                    raise OSError(errno.EBADF, "closed")
                os.fstat(dev.fd)
            except OSError as exc:
                self.detach(dev, f"invalid fd: {exc}")

    # -- reading -----------------------------------------------------------

    def read_device(self, dev):
        try:
            events = list(dev.read())
        except BlockingIOError:
            return
        except OSError as exc:
            reason = errno.errorcode.get(exc.errno, str(exc))
            self.detach(dev, reason)
            return

        role = self.role_of(dev)
        for event in events:
            if role == ROLE_KNOB and self.knobs.get(dev.path) is not dev:
                break  # detached while handling an earlier event
            if event.type == ecodes.EV_SYN and event.code == ecodes.SYN_DROPPED:
                if role == ROLE_KEYBOARD:
                    self._resync_alt(dev)
                continue
            if event.type != ecodes.EV_KEY:
                continue
            if role == ROLE_KNOB:
                self.handle_knob(event.code, event.value)
            else:
                self.handle_keyboard(dev.path, event.code, event.value)

    def _resync_alt(self, dev):
        try:
            self.alt_down[dev.path] = set(dev.active_keys()) & ALT_KEYS
        except OSError:
            pass

    # -- behaviour ---------------------------------------------------------

    def handle_keyboard(self, path, code, value):
        if code not in ALT_KEYS or value == 2:   # ignore autorepeat
            return
        was_held = self.alt_held
        pressed = self.alt_down.setdefault(path, set())
        if value == 1:
            pressed.add(code)
        elif value == 0:
            pressed.discard(code)
        if self.alt_held and not was_held:
            # Hand control to the physical Alt: drop our synthetic one.
            self.close_switcher("physical Alt pressed")

    def handle_knob(self, code, value):
        if value != 1:          # act on press only; ignore release/repeat
            return
        if code == KNOB_CLOCKWISE:
            direction = "RIGHT"
        elif code == KNOB_COUNTERCLOCKWISE:
            direction = "LEFT"
        elif code == KNOB_CLICK:
            self.close_switcher("knob click")
            return
        else:
            return

        if self.alt_held:
            self.switch_workspace(direction)
        else:
            self.rotate_window(direction)

    def rotate_window(self, direction):
        if not self.switcher_active:
            self.kb.press(ecodes.KEY_LEFTALT)
            self.switcher_active = True
        try:
            if direction == "RIGHT":
                self.kb.tap(ecodes.KEY_TAB)
            else:
                self.kb.press(ecodes.KEY_LEFTSHIFT)
                try:
                    self.kb.tap(ecodes.KEY_TAB)
                finally:
                    self.kb.release(ecodes.KEY_LEFTSHIFT)
        finally:
            if self._switcher_timeout > 0:
                self._switcher_deadline = self._clock() + self._switcher_timeout
        log.debug("WINDOW %s", direction)

    def switch_workspace(self, direction):
        arrow = ecodes.KEY_RIGHT if direction == "RIGHT" else ecodes.KEY_LEFT
        self.kb.press(ecodes.KEY_LEFTCTRL)
        try:
            self.kb.tap(arrow)
        finally:
            self.kb.release(ecodes.KEY_LEFTCTRL)
        log.debug("WORKSPACE %s", direction)

    def close_switcher(self, reason):
        if not self.switcher_active:
            return
        self.switcher_active = False
        self._switcher_deadline = None
        try:
            self.kb.release(ecodes.KEY_LEFTALT)
        except OSError as exc:
            log.warning("Releasing Alt failed: %s", exc)
        # Belt and braces: nothing synthetic may stay down once idle.
        self.kb.release_all()
        log.debug("WINDOW SELECTED (%s)", reason)

    def check_timeouts(self):
        if (self.switcher_active and self._switcher_deadline is not None
                and self._clock() >= self._switcher_deadline):
            self.close_switcher("idle auto-commit")

    def next_timeout(self):
        """select() timeout: until the next rescan or switcher deadline."""
        now = self._clock()
        deadlines = []
        if self.poll_always or not self.complete:
            deadlines.append(self._next_scan)
        if self.switcher_active and self._switcher_deadline is not None:
            deadlines.append(self._switcher_deadline)
        if not deadlines:
            return None
        return max(0.0, min(deadlines) - now)

    # -- main loop -----------------------------------------------------------

    def run(self, udev=None):
        udev_fd = udev.fileno() if udev else None
        self.poll_always = udev_fd is None
        self.scan()
        while True:
            fd_map = {dev.fd: dev for _, dev in self.devices()}
            watch = list(fd_map)
            if udev_fd is not None:
                watch.append(udev_fd)

            try:
                ready, _, _ = select.select(watch, [], [], self.next_timeout())
            except (OSError, ValueError) as exc:
                log.debug("select failed: %s", exc)
                self.drop_invalid_fds()
                continue

            rescan = False
            for fd in ready:
                if fd == udev_fd:
                    rescan = udev.drain() or rescan
                    continue
                dev = fd_map.get(fd)
                # Skip devices detached earlier in this iteration.
                if dev is not None and dev.fd == fd and any(
                        d is dev for _, d in self.devices()):
                    self.read_device(dev)

            self.check_timeouts()
            if rescan or ((self.poll_always or not self.complete)
                          and self._clock() >= self._next_scan):
                self.scan()

    def shutdown(self):
        """Release every synthetic key, ungrab and close all devices."""
        self._stopping = True
        self.close_switcher("shutdown")
        self.kb.release_all()
        self.detach_all("shutdown")


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

def _raise_shutdown(signum, _frame):
    raise Shutdown(signal.Signals(signum).name)


def main():
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.DEBUG if os.environ.get("KNOB_DEBUG") == "1" else logging.INFO,
        format="%(levelname)s %(message)s",
    )

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, _raise_shutdown)

    try:
        uinput = UInput(name=VIRTUAL_NAME)
    except (OSError, UInputError) as exc:
        log.error("Cannot create virtual keyboard via /dev/uinput: %s. "
                  "Check the knobctl udev rule and group membership.", exc)
        return EXIT_CONFIG

    keyboard = SyntheticKeyboard(uinput)
    controller = Controller(keyboard)
    udev = UdevWatcher()
    exit_code = 0

    log.info("LF82R3 knob controller started (switcher auto-commit: %s)",
             f"{SWITCHER_TIMEOUT:g}s" if SWITCHER_TIMEOUT else "off, click only")
    sd_notify("READY=1")
    try:
        controller.run(udev)
    except Shutdown as exc:
        log.info("Stopping (%s)", exc)
    except Exception:
        log.exception("Unexpected error; releasing keys and exiting")
        exit_code = 1
    finally:
        # Do not let a second signal interrupt cleanup.
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, signal.SIG_IGN)
        sd_notify("STOPPING=1")
        try:
            controller.shutdown()
        finally:
            keyboard.close()
        log.info("Controller stopped; volume keys restored")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
