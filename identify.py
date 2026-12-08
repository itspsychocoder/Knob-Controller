#!/usr/bin/python3
"""Find the values to put in listener.py's configuration block.

    python3 identify.py            list input devices (no root needed)
    sudo python3 identify.py --watch
                                   print every key event with the device it
                                   came from: turn the knob, click it, press
                                   Alt, then Ctrl+C.

Nothing is grabbed or changed; devices are only read.
"""

import os
import select
import sys

SYSFS_INPUT = "/sys/class/input"


def read(path):
    try:
        with open(path) as fh:
            return fh.read().strip()
    except OSError:
        return "?"


def list_devices():
    rows = []
    for entry in os.listdir(SYSFS_INPUT):
        if not entry.startswith("event"):
            continue
        base = os.path.join(SYSFS_INPUT, entry, "device")
        rows.append((int(entry[5:]), entry, read(f"{base}/id/vendor"),
                     read(f"{base}/id/product"), read(f"{base}/name")))
    return [row[1:] for row in sorted(rows)]


def show_list():
    print(f"{'node':<10} {'vendor:product':<15} name")
    for entry, vendor, product, name in list_devices():
        print(f"{entry:<10} {vendor}:{product:<10} {name}")
    print("\nNext: sudo python3 identify.py --watch   "
          "(then turn the knob, click it, press Alt)")


def watch():
    from evdev import InputDevice, ecodes

    devices = {}
    for entry, vendor, product, name in list_devices():
        try:
            dev = InputDevice(f"/dev/input/{entry}")
        except OSError:
            continue
        devices[dev.fd] = (dev, f"{entry} {vendor}:{product} '{name}'")
    if not devices:
        sys.exit("No readable input devices: run with sudo.")

    print("Watching. Turn the knob, click it, press Alt. Ctrl+C to stop.\n")
    try:
        while True:
            ready, _, _ = select.select(list(devices), [], [])
            for fd in ready:
                dev, label = devices[fd]
                try:
                    events = list(dev.read())
                except OSError:
                    del devices[fd]
                    continue
                for ev in events:
                    if ev.type == ecodes.EV_KEY and ev.value == 1:
                        key = ecodes.KEY.get(ev.code) or ecodes.BTN.get(ev.code, ev.code)
                        if isinstance(key, list):
                            key = key[0]
                        print(f"{key:<20} from {label}")
    except KeyboardInterrupt:
        print()


if __name__ == "__main__":
    watch() if "--watch" in sys.argv else show_list()
