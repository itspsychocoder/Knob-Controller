# Knob Controller

Turn a keyboard's rotary knob into a GNOME window and workspace switcher on
Wayland, with a Quick Settings toggle and USB hot-plug support.

Built and tested for the LinkerFoo LF82R3 / BY Tech gaming keyboard, over
USB cable and its 2.4 GHz dongle. Other
keyboards with a volume knob work after changing a few values; see
[Using a different keyboard](#using-a-different-keyboard).

| Action | Result |
|---|---|
| Rotate | Move forward / backward through the window switcher (Alt+Tab) |
| Stop rotating for 1 s | Select the highlighted window |
| Click the knob | Select the highlighted window immediately |
| Hold Alt + rotate | Next / previous workspace |
| Quick Settings toggle off | Knob controls the volume again |

The virtual Alt is never held longer than 1 s after the last rotation, so
typing right after using the knob is safe. Change the delay with
`KNOB_SWITCHER_TIMEOUT` in the service file (`0` = select only on click,
not recommended). See the docstring at the top of `listener.py` for the
architecture.

Tested on Ubuntu with GNOME Shell 50 (Wayland).

## Repository layout

| Path | Installed to |
|---|---|
| `listener.py` | `~/knob-controller/listener.py` (run by the service) |
| `systemd/knob-controller.service` | `~/.config/systemd/user/` |
| `extension/knob-controller@psycho.local/` | `~/.local/share/gnome-shell/extensions/` |
| `udev/70-lf82r3-knob.rules` | `/etc/udev/rules.d/` |
| `identify.py` | Helper that finds the values for another keyboard |
| `test_listener.py` | Unit tests with fake devices (no hardware needed) |
| `test_virtual.py` | Manual uinput smoke test (sends Ctrl+Alt+Right) |

## Install

The service runs as your user, not root. Access to the keyboard and
`/dev/uinput` comes from a dedicated `knobctl` group, so you don't need to
join the broad `input` group.

    # 1. Dependencies (system Python: the service runs /usr/bin/python3)
    sudo apt install python3-evdev python3-pyudev   # pyudev is optional

    # 2. Code: the service expects the repo at ~/knob-controller
    git clone https://github.com/itspsychocoder/Knob-Controller.git ~/knob-controller

    # 3. Permissions: group + udev rules, then log out and back in
    sudo groupadd --system knobctl
    sudo usermod -aG knobctl "$USER"
    sudo cp ~/knob-controller/udev/70-lf82r3-knob.rules /etc/udev/rules.d/
    sudo udevadm control --reload && sudo udevadm trigger

    # 4. Service
    mkdir -p ~/.config/systemd/user
    cp ~/knob-controller/systemd/knob-controller.service ~/.config/systemd/user/
    systemctl --user daemon-reload
    systemctl --user enable --now knob-controller.service

    # 5. Quick Settings toggle (log out and back in, then enable it)
    cp -r ~/knob-controller/extension/knob-controller@psycho.local \
          ~/.local/share/gnome-shell/extensions/
    gnome-extensions enable knob-controller@psycho.local

Without `python3-pyudev`, the controller re-scans sysfs every 2 s, but only
while the keyboard is unplugged.

## Using a different keyboard

The controller works with any keyboard whose knob shows up as ordinary key
presses, as most "volume knobs" do (Volume Up / Volume Down / Mute). You
need to tell it which device to use. There are four steps.

### 1. Find your keyboard's USB ID and interface names

    python3 identify.py

This lists every input device. A USB keyboard usually appears several times
with the same `vendor:product` ID, once per interface, for example:

    event18    258a:010c       BY Tech Gaming Keyboard
    event20    258a:010c       BY Tech Gaming Keyboard Consumer Control
    event21    258a:010c       BY Tech Gaming Keyboard

The `eventN` numbers change after re-plugging; the controller never uses
them. Only the ID and names matter.

### 2. Find which interface the knob uses and which keys it sends

    sudo python3 identify.py --watch

Turn the knob both ways, click it, then press Alt. You get one line per key:

    KEY_VOLUMEUP         from event20 258a:010c 'BY Tech Gaming Keyboard Consumer Control'
    KEY_VOLUMEDOWN       from event20 258a:010c 'BY Tech Gaming Keyboard Consumer Control'
    KEY_MUTE             from event20 258a:010c 'BY Tech Gaming Keyboard Consumer Control'
    KEY_LEFTALT          from event18 258a:010c 'BY Tech Gaming Keyboard'

Note down:

* the USB ID (`vendor:product`)
* the interface name of the knob lines (`knob`)
* the interface name of the Alt line (`keyboard`)
* the three key names the knob sends

A wireless keyboard usually shows up with a **different** USB ID and
different names when it uses its dongle (or Bluetooth) instead of the cable.
Repeat steps 1 and 2 for each connection type you use.

**Important:** the knob interface is *grabbed* while the service runs, so
everything else on that interface stops reaching the desktop. Most keyboards
put the knob on a separate "Consumer Control" interface together with media
keys, which is fine. If your knob sends its keys on the **same** interface as
the letters, don't use this controller as is: it would block your typing.

### 3. Edit the configuration block

At the top of `listener.py` (marked `ADAPT THIS BLOCK`):

```python
DEVICES = [
    dict(label="LF82R3 USB cable", vendor=0x258A, product=0x010C,   # "258a:010c"
         knob="BY Tech Gaming Keyboard Consumer Control",
         keyboard="BY Tech Gaming Keyboard"),
    dict(label="LF82R3 2.4 GHz dongle", vendor=0x3554, product=0xFA09,
         knob="CX 2.4G Wireless Receiver Consumer Control",
         keyboard="CX 2.4G Wireless Receiver"),
]
KNOB_CLOCKWISE = ecodes.KEY_VOLUMEUP
KNOB_COUNTERCLOCKWISE = ecodes.KEY_VOLUMEDOWN
KNOB_CLICK = ecodes.KEY_MUTE
```

Replace the entries with your own: one `dict(...)` per connection type,
with the exact names `identify.py` printed. Use the key names from step 2,
for example `ecodes.KEY_NEXTSONG`. If the directions feel reversed, swap
`KNOB_CLOCKWISE` and `KNOB_COUNTERCLOCKWISE`. If your knob can't be clicked,
set `KNOB_CLICK` to any key the knob interface never sends, such as
`ecodes.KEY_F24`, and rely on the 1 s auto-select.

### 4. Update the udev rule and restart

In `udev/70-lf82r3-knob.rules`, put one line per connection type with your
IDs (lowercase, no `0x`). Without it the service isn't allowed to open the
keyboard and keeps reporting "Keyboard disconnected". Then:

    sudo cp ~/knob-controller/udev/70-lf82r3-knob.rules /etc/udev/rules.d/
    sudo udevadm control --reload && sudo udevadm trigger
    systemctl --user restart knob-controller.service
    systemctl --user status knob-controller.service   # should say Status: "Active"

`Keyboard disconnected` means the ID or names don't match.
`Knob interface unavailable` means the knob name doesn't match, or another
program has grabbed it. Run `journalctl --user -u knob-controller.service`
for details.

### Not supported

* Knobs that send something other than key presses (scroll-wheel or dial
  events). That would need code changes in `handle_knob`.
* Knobs that only work through vendor software.
* Desktops other than GNOME: the Quick Settings toggle is a GNOME Shell
  extension, and the shortcuts (Alt+Tab, Ctrl+Left/Right) are GNOME's.
  Workspace switching uses Ctrl+Left/Right while Alt is held, which GNOME
  sees as Ctrl+Alt+Left/Right.

## Commands

    # tests
    /usr/bin/python3 -m unittest -v test_listener.py

    # state / logs
    systemctl --user status knob-controller.service     # "Status:" line
    journalctl --user -u knob-controller.service -f

    # verbose per-event logging, foreground (stop the service first)
    systemctl --user stop knob-controller.service
    KNOB_DEBUG=1 /usr/bin/python3 ~/knob-controller/listener.py

    # extension: GNOME Shell on Wayland caches extension JS modules, so a
    # changed extension.js loads only after log out / log in.
    journalctl --user -b -g "Knob Controller" /usr/bin/gnome-shell

## Toggle subtitles

| Subtitle | Meaning |
|---|---|
| Active | knob grabbed and Alt key tracked |
| Keyboard disconnected | service running, waiting for the keyboard |
| No permission: install the udev rule | keyboard found, but the udev rule for its USB ID is missing |
| Active (Alt key not detected) | knob works; Alt+rotate unavailable |
| Knob interface unavailable | knob interface missing or grabbed by another program |
| Restarting after error… / Failed – see journal | crash; check `journalctl` |
| Controller disabled | service stopped; knob controls volume |

Turning the extension off (or locking the screen, which disables
extensions) does **not** stop the service. Use the toggle.

## License

MIT
