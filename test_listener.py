"""Unit tests for listener.py using fake evdev devices (no hardware needed).

Run:  /usr/bin/python3 -m unittest -v test_listener.py
"""

import errno
import os
import unittest

from evdev import ecodes as e

import listener
from listener import ROLE_KEYBOARD, ROLE_KNOB, Controller, SyntheticKeyboard


class FakeUInput:
    def __init__(self):
        self.log = []
        self.down = set()
        self.fail = False

    def write(self, etype, code, value):
        if self.fail:
            raise OSError(errno.ENODEV, "uinput gone")
        self.log.append((code, value))
        if value:
            self.down.add(code)
        else:
            self.down.discard(code)

    def syn(self):
        pass

    def close(self):
        pass


class Event:
    def __init__(self, etype, code, value):
        self.type, self.code, self.value = etype, code, value


class FakeDevice:
    _next_fd = 100

    def __init__(self, path, name, keys, active=()):
        self.path, self.name = path, name
        self._keys = list(keys)
        self._active = list(active)
        self.fd = FakeDevice._next_fd
        FakeDevice._next_fd += 1
        self.grabbed = False
        self.pending = []
        self.error = None
        self.grab_error = None

    def capabilities(self):
        return {e.EV_KEY: self._keys}

    def active_keys(self):
        return list(self._active)

    def grab(self):
        if self.grab_error:
            raise OSError(self.grab_error, "busy")
        self.grabbed = True

    def ungrab(self):
        self.grabbed = False

    def read(self):
        if self.error:
            raise OSError(self.error, os.strerror(self.error))
        events, self.pending = self.pending, []
        return iter(events)

    def close(self):
        self.fd = -1


class World:
    """Simulated set of present device nodes."""

    def __init__(self):
        self.nodes = {}       # path -> (role, factory)
        self.time = 0.0
        self.opened = []

    def plug(self, active_alt=()):
        self.nodes = {
            "/dev/input/event20": (ROLE_KNOB, lambda: FakeDevice(
                "/dev/input/event20", listener.DEVICES[0]["knob"],
                [e.KEY_VOLUMEUP, e.KEY_VOLUMEDOWN, e.KEY_MUTE])),
            "/dev/input/event18": (ROLE_KEYBOARD, lambda: FakeDevice(
                "/dev/input/event18", listener.DEVICES[0]["keyboard"],
                [e.KEY_A, e.KEY_LEFTALT, e.KEY_RIGHTALT, e.KEY_VOLUMEUP],
                active_alt)),
            # Second interface with the same name but no Alt keys.
            "/dev/input/event21": (ROLE_KEYBOARD, lambda: FakeDevice(
                "/dev/input/event21", listener.DEVICES[0]["keyboard"], [e.KEY_A])),
        }

    def unplug(self):
        self.nodes = {}

    def discover(self):
        return sorted((role, p) for p, (role, _) in self.nodes.items())

    def open(self, path):
        if path not in self.nodes:
            raise OSError(errno.ENOENT, "gone")
        dev = self.nodes[path][1]()
        self.opened.append(dev)
        return dev


class ControllerTest(unittest.TestCase):
    def setUp(self):
        self.world = World()
        self.ui = FakeUInput()
        self.kb = SyntheticKeyboard(self.ui)
        # Node identity: fake os.stat-based identity so rejection caching works.
        self._orig_ident = listener._node_identity
        listener._node_identity = lambda p: (p,) if p in self.world.nodes else None
        self.c = Controller(self.kb, opener=self.world.open,
                            discover=self.world.discover,
                            clock=lambda: self.world.time, switcher_timeout=15)
        self.c.poll_always = False       # behave as if pyudev is installed

    def tearDown(self):
        listener._node_identity = self._orig_ident

    def knob(self, code, value=1):
        self.c.handle_knob(code, value)

    def alt(self, value, code=e.KEY_LEFTALT):
        self.c.handle_keyboard("/dev/input/event18", code, value)

    def assertNothingHeld(self):
        self.assertEqual(self.ui.down, set())
        self.assertEqual(self.kb.held, set())

    # -- discovery ---------------------------------------------------------

    def test_absent_device_waits_quietly(self):
        self.c.scan()
        self.assertFalse(self.c.complete)
        self.assertEqual(self.c._status, "Keyboard disconnected")
        self.assertEqual(self.c.next_timeout(), listener.RESCAN_INTERVAL)
        self.c.poll_always = False

    def test_attach_picks_alt_interface_and_grabs_only_knob(self):
        self.world.plug()
        self.c.scan()
        self.assertTrue(self.c.complete)
        self.assertEqual(list(self.c.keyboards), ["/dev/input/event18"])
        self.assertTrue(self.c.knob.grabbed)
        self.assertFalse(self.c.keyboards["/dev/input/event18"].grabbed)
        self.c.poll_always = False                  # pyudev present
        self.assertIsNone(self.c.next_timeout())   # nothing to poll for

    def test_dongle_and_cable_both_grabbed(self):
        self.world.plug()
        dongle = listener.DEVICES[1]
        self.world.nodes["/dev/input/event30"] = (ROLE_KNOB, lambda: FakeDevice(
            "/dev/input/event30", dongle["knob"],
            [e.KEY_VOLUMEUP, e.KEY_VOLUMEDOWN, e.KEY_MUTE]))
        self.c.scan()
        self.assertEqual(sorted(self.c.knobs), ["/dev/input/event20", "/dev/input/event30"])
        self.assertTrue(all(k.grabbed for k in self.c.knobs.values()))
        # Unplugging one connection keeps the other working.
        gone = self.c.knobs["/dev/input/event20"]
        gone.error = errno.ENODEV
        self.c.read_device(gone)
        self.assertEqual(list(self.c.knobs), ["/dev/input/event30"])
        self.c.handle_knob(e.KEY_VOLUMEUP, 1)
        self.assertTrue(self.c.switcher_active)

    def test_unknown_name_rejected(self):
        self.world.nodes = {"/dev/input/event5": (ROLE_KNOB, lambda: FakeDevice(
            "/dev/input/event5", "Some Other Consumer Control",
            [e.KEY_VOLUMEUP, e.KEY_VOLUMEDOWN, e.KEY_MUTE]))}
        self.c.scan()
        self.assertEqual(self.c.knobs, {})

    def test_without_pyudev_keeps_rescanning_when_complete(self):
        self.world.plug()
        self.c.poll_always = True
        self.c.scan()
        self.assertTrue(self.c.complete)
        self.assertEqual(self.c.next_timeout(), listener.RESCAN_INTERVAL)

    def test_permission_denied_status(self):
        self.world.plug()
        def denied(path):
            raise PermissionError(errno.EACCES, "denied")
        self.c._opener = denied
        self.c.scan()
        self.assertEqual(self.c._status, "No permission: install the udev rule")
        self.c._opener = self.world.open
        self.c.scan()
        self.assertEqual(self.c._status, "Active")

    def test_rejected_interface_not_reopened(self):
        self.world.plug()
        self.c.scan()
        n = len(self.world.opened)
        self.c.scan()
        self.assertEqual(len(self.world.opened), n)

    def test_partial_availability(self):
        self.world.plug()
        knob_only = {"/dev/input/event20": self.world.nodes["/dev/input/event20"]}
        self.world.nodes = knob_only
        self.c.scan()
        self.assertIsNotNone(self.c.knob)
        self.assertFalse(self.c.complete)
        self.knob(e.KEY_VOLUMEUP)          # still works without Alt tracking
        self.assertTrue(self.c.switcher_active)
        self.world.plug()
        self.c.scan()
        self.assertTrue(self.c.complete)

    def test_grab_busy_retries(self):
        self.world.plug()
        orig = self.world.nodes["/dev/input/event20"]
        def busy():
            d = orig[1]()
            d.grab_error = errno.EBUSY
            return d
        self.world.nodes["/dev/input/event20"] = (ROLE_KNOB, busy)
        self.c.scan()
        self.assertIsNone(self.c.knob)
        self.world.nodes["/dev/input/event20"] = orig
        self.c.scan()
        self.assertIsNotNone(self.c.knob)

    # -- behaviour -----------------------------------------------------------

    def test_rotate_and_click(self):
        self.world.plug(); self.c.scan()
        self.knob(e.KEY_VOLUMEUP)
        self.knob(e.KEY_VOLUMEUP, 0)
        self.knob(e.KEY_VOLUMEUP, 2)       # repeat ignored
        self.knob(e.KEY_VOLUMEDOWN)
        self.assertEqual(self.ui.down, {e.KEY_LEFTALT})
        taps = [c for c, v in self.ui.log if v == 1 and c == e.KEY_TAB]
        self.assertEqual(len(taps), 2)
        self.assertIn((e.KEY_LEFTSHIFT, 1), self.ui.log)
        self.knob(e.KEY_MUTE)
        self.assertNothingHeld()
        self.assertFalse(self.c.switcher_active)

    def test_alt_rotate_switches_workspace(self):
        self.world.plug(); self.c.scan()
        self.alt(1, e.KEY_RIGHTALT)
        self.knob(e.KEY_VOLUMEUP)
        self.knob(e.KEY_VOLUMEDOWN)
        self.assertEqual(
            [x for x in self.ui.log if x[0] in (e.KEY_LEFTCTRL, e.KEY_LEFT, e.KEY_RIGHT)],
            [(e.KEY_LEFTCTRL, 1), (e.KEY_RIGHT, 1), (e.KEY_RIGHT, 0), (e.KEY_LEFTCTRL, 0),
             (e.KEY_LEFTCTRL, 1), (e.KEY_LEFT, 1), (e.KEY_LEFT, 0), (e.KEY_LEFTCTRL, 0)])
        self.assertFalse(self.c.switcher_active)
        self.alt(0, e.KEY_RIGHTALT)
        self.knob(e.KEY_VOLUMEUP)
        self.assertTrue(self.c.switcher_active)

    def test_alt_held_before_start(self):
        self.world.plug(active_alt=[e.KEY_LEFTALT])
        self.c.scan()
        self.knob(e.KEY_VOLUMEUP)
        self.assertFalse(self.c.switcher_active)
        self.assertIn((e.KEY_LEFTCTRL, 1), self.ui.log)

    def test_both_alts_tracked(self):
        self.world.plug(); self.c.scan()
        self.alt(1, e.KEY_LEFTALT); self.alt(1, e.KEY_RIGHTALT)
        self.alt(0, e.KEY_LEFTALT)
        self.assertTrue(self.c.alt_held)
        self.alt(0, e.KEY_RIGHTALT)
        self.assertFalse(self.c.alt_held)

    def test_physical_alt_closes_switcher(self):
        self.world.plug(); self.c.scan()
        self.knob(e.KEY_VOLUMEUP)
        self.alt(1)
        self.assertNothingHeld()
        self.alt(2)                         # autorepeat: no effect
        self.alt(0)
        self.assertNothingHeld()

    def test_failsafe_timeout(self):
        self.world.plug(); self.c.scan()
        self.knob(e.KEY_VOLUMEUP)
        self.assertEqual(self.c.next_timeout(), 15)
        self.world.time = 10
        self.knob(e.KEY_VOLUMEUP)           # activity extends the deadline
        self.world.time = 20
        self.c.check_timeouts()
        self.assertTrue(self.c.switcher_active)
        self.world.time = 25
        self.c.check_timeouts()
        self.assertNothingHeld()

    def test_default_auto_commit_after_one_second(self):
        self.assertEqual(listener.SWITCHER_TIMEOUT, 1.0)
        c = Controller(self.kb, opener=self.world.open, discover=self.world.discover,
                       clock=lambda: self.world.time)
        self.world.plug(); c.scan()
        c.handle_knob(e.KEY_VOLUMEUP, 1)
        self.world.time = 0.6
        c.handle_knob(e.KEY_VOLUMEUP, 1)      # still rotating: stays open
        self.world.time = 1.5
        c.check_timeouts()
        self.assertTrue(c.switcher_active)
        self.world.time = 1.6
        c.check_timeouts()                    # 1 s after last rotation
        self.assertFalse(c.switcher_active)
        self.assertNothingHeld()

    # -- hot-plug / errors ---------------------------------------------------

    def test_disconnect_while_switching_releases_alt_and_recovers(self):
        self.world.plug(); self.c.scan()
        self.knob(e.KEY_VOLUMEUP)
        knob, kbd = self.c.knob, self.c.keyboards["/dev/input/event18"]
        self.world.unplug()
        knob.error = kbd.error = errno.ENODEV
        self.c.read_device(knob)
        self.c.read_device(kbd)
        self.assertNothingHeld()
        self.assertIsNone(self.c.knob)
        self.assertEqual(self.c.keyboards, {})
        self.assertEqual(knob.fd, -1)
        self.assertEqual(self.c._status, "Keyboard disconnected")
        self.c.scan()                        # still absent: no crash
        self.world.plug()
        self.c.scan()
        self.assertTrue(self.c.complete)
        self.assertTrue(self.c.knob.grabbed)
        self.knob(e.KEY_VOLUMEUP)
        self.assertTrue(self.c.switcher_active)

    def test_keyboard_disconnect_drops_alt_state(self):
        self.world.plug(); self.c.scan()
        self.alt(1)
        kbd = self.c.keyboards["/dev/input/event18"]
        kbd.error = errno.ENODEV
        self.c.read_device(kbd)
        self.assertFalse(self.c.alt_held)

    def test_invalid_fd_detected(self):
        self.world.plug(); self.c.scan()
        self.c.knob.fd = -1
        self.c.drop_invalid_fds()
        self.assertIsNone(self.c.knob)

    def test_events_from_read(self):
        self.world.plug(); self.c.scan()
        self.c.knob.pending = [Event(e.EV_MSC, 4, 1), Event(e.EV_KEY, e.KEY_VOLUMEUP, 1),
                               Event(e.EV_SYN, 0, 0)]
        self.c.read_device(self.c.knob)
        self.assertTrue(self.c.switcher_active)

    def test_shutdown_releases_everything(self):
        self.world.plug(); self.c.scan()
        self.knob(e.KEY_VOLUMEUP)
        knob = self.c.knob
        self.c.shutdown()
        self.assertNothingHeld()
        self.assertFalse(knob.grabbed)
        self.assertEqual(self.c.devices(), [])

    def test_uinput_failure_mid_sequence_tracks_held_keys(self):
        self.world.plug(); self.c.scan()
        self.knob(e.KEY_VOLUMEUP)
        self.ui.fail = True
        with self.assertRaises(OSError):
            self.knob(e.KEY_VOLUMEDOWN)
        self.ui.fail = False
        self.c.shutdown()
        self.assertNothingHeld()


class DiscoveryTest(unittest.TestCase):
    def test_sysfs_discovery_runs(self):
        # Works on any machine: returns only LF82R3 interfaces.
        for role, path in listener.discover_interfaces():
            self.assertIn(role, (ROLE_KNOB, ROLE_KEYBOARD))
            self.assertTrue(path.startswith("/dev/input/event"))


if __name__ == "__main__":
    unittest.main()
