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

failures = []


def check(name, condition, detail=""):
    print(f"  {'PASS' if condition else 'FAIL'}  {name} {'' if condition else detail}")
    if not condition:
        failures.append(name)


def main():
    original_mainloop = tk.Tk.mainloop

    def fake_mainloop(self, *args, **kwargs):
        self.after(30_000, self.quit)
        original_mainloop(self, *args, **kwargs)

    tk.Tk.mainloop = fake_mainloop

    app = rest_eyes2.EyeRestApp(listen_only=True, sync_default=False)
    app.block_var.set(False)
    app.manual_duration_var.set(2)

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