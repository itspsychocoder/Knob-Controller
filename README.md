# LF82R3 Knob Controller

Turn the rotary knob of the LinkerFoo LF82R3 / BY Tech gaming keyboard into a
GNOME window and workspace switcher on Wayland, with a Quick Settings toggle
and USB hot-plug support.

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
| `test_listener.py` | Unit tests with fake devices (no hardware needed) |
| `test_virtual.py` | Manual uinput smoke test (sends Ctrl+Alt+Right) |

## Install

The service runs as your user, not root. Access to the keyboard and
`/dev/uinput` comes from a dedicated `knobctl` group, so you don't need to
join the broad `input` group.

    # 1. Dependencies (system Python: the service runs /usr/bin/python3)
    sudo apt install python3-evdev python3-pyudev   # pyudev is optional

    # 2. Code: the service expects the repo at ~/knob-controller
    git clone https://github.com/itspsychocoder/lf82r3-knob-controller.git ~/knob-controller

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

## Other keyboards

The device is matched by USB ID `258a:010c` and the interface names
`BY Tech Gaming Keyboard Consumer Control` / `BY Tech Gaming Keyboard`.
Other knob keyboards whose knob sends Volume Up / Volume Down / Mute should
work after you change `USB_VENDOR`, `USB_PRODUCT`, `KNOB_NAME` and
`KEYBOARD_NAME` at the top of `listener.py` and the IDs in the udev rule.
Find the values with:

    lsusb
    cat /proc/bus/input/devices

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
| Active (Alt key not detected) | knob works; Alt+rotate unavailable |
| Knob interface unavailable | knob interface missing or grabbed by another program |
| Restarting after error… / Failed – see journal | crash; check `journalctl` |
| Controller disabled | service stopped; knob controls volume |

Turning the extension off (or locking the screen, which disables
extensions) does **not** stop the service. Use the toggle.

## License

MIT
