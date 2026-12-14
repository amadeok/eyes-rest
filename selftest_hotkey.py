"""Live hotkey test: presses the configured combo for real and expects a break.

Run: python selftest_hotkey.py
The screen goes black for ~2 s.
"""

import os
import sys
import tempfile
import time
import tkinter as tk

_settings = os.path.join(tempfile.gettempdir(), f"eye_rest_test_hotkey_{os.getpid()}.json")
if os.path.exists(_settings):
    os.remove(_settings)
os.environ["EYE_REST_SETTINGS"] = _settings

import rest_eyes2


def _free_combo(preferred=("ctrl+alt+f10", "ctrl+alt+f11", "ctrl+alt+p", "ctrl+alt+j")):
    """Pick a combo no other process has registered.

    A real eye-rest instance (or any other app) may already own the default
    ctrl+alt+b, which would make RegisterHotKey fail and the test meaningless.
    """
    import ctypes
    user32 = ctypes.windll.user32
    MOD = {"ctrl": 0x2, "alt": 0x1, "shift": 0x4, "win": 0x8}
    NOREPEAT = 0x4000

    def vk_for(key):
        key = key.lower()
        if len(key) == 1:
            return ord(key.upper())
        if key.startswith("f") and key[1:].isdigit():
            return 0x70 + int(key[1:]) - 1          # F1 = 0x70
        return None

    for idx, combo in enumerate(preferred):
        parts = combo.split("+")
        mods = 0
        for part in parts[:-1]:
            mods |= MOD[part]
        vk = vk_for(parts[-1])
        if vk is None:
            continue
        if user32.RegisterHotKey(None, 9800 + idx, mods | NOREPEAT, vk):
            user32.UnregisterHotKey(None, 9800 + idx)
            return combo
    return None

failures = []


def check(name, condition, detail=""):
    print(f"  {'PASS' if condition else 'FAIL'}  {name} {'' if condition else detail}")
    if not condition:
        failures.append(name)


def main():
    # Do not enter the real Tk loop; the test drives it with root.update().
    tk.Tk.mainloop = lambda self, *a, **k: None

    app = rest_eyes2.EyeRestApp(listen_only=True, sync_default=False)
    app.block_var.set(False)
    app.manual_duration_var.set(2)

    combo = _free_combo()
    if combo is None:
        print("  SKIP  no free hotkey combo to test with")
        app.quit_app()
        return 0
    app.hotkey_var.set(combo)
    app.reload_hotkeys()

    shown = []
    real_show = app.show_popup

    def record_show(window, duration=None, block_input=None):
        shown.append(duration)
        real_show(window, duration=duration, block_input=block_input)

    app.show_popup = record_show

    def pump(seconds):
        end = time.time() + seconds
        while time.time() < end:
            app.root.update()
            time.sleep(0.02)

    pump(1.0)
    check("hotkey registered", app._hk_stop is not None and not app._hk_stop.is_set(),
          "stop event set -> registration failed")

    combo = app.hotkey_var.get()
    print(f"  injecting real keystroke for '{combo}' ...")
    from loge2 import inject
    inject.combo(combo)
    pump(4.0)

    check("hotkey produced a break", len(shown) == 1, f"shown={shown}")
    if shown:
        check("hotkey used manual duration", abs(shown[0] - 2) < 0.01, f"{shown[0]}")

    # A second press must work as well.
    inject.combo(combo)
    pump(4.0)
    check("hotkey works repeatedly", len(shown) == 2, f"shown={len(shown)}")

    app.quit_app()

    print()
    if failures:
        print(f"{len(failures)} FAILURE(S): {failures}")
        return 1
    print("hotkey checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())