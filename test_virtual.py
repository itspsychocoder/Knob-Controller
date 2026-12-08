
from evdev import UInput, ecodes
import time

ui = UInput()

def key(code, value):
    ui.write(ecodes.EV_KEY, code, value)
    ui.syn()

print("Switching to the next workspace in 2 seconds...")
time.sleep(2)

key(ecodes.KEY_LEFTCTRL, 1)
key(ecodes.KEY_LEFTALT, 1)
key(ecodes.KEY_RIGHT, 1)

time.sleep(0.1)

key(ecodes.KEY_RIGHT, 0)
key(ecodes.KEY_LEFTALT, 0)
key(ecodes.KEY_LEFTCTRL, 0)

print("Shortcut sent!")

ui.close()
