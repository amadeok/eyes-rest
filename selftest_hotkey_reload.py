"""Verify the hotkey can be changed at runtime without leaking bindings.

Run: python selftest_hotkey_reload.py
"""

import os
import sys
import tempfile
import time
import tkinter as tk

# Fresh settings file per run: a leftover one from a previous run would carry
# the disabled hotkey / short durations and make the assertions meaningless.
_settings = os.path.join(tempfile.gettempdir(), f"eye_rest_test_reload_{os.getpid()}.json")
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
    tk.Tk.mainloop = lambda self, *a, **k: None

    app = rest_eyes2.EyeRestApp(listen_only=True, sync_default=False)
    app.block_var.set(False)
    app.manual_duration_var.set(1)

    shown = []
    app.show_popup = lambda w, duration=None, block_input=None: shown.append(duration)

    def pump(seconds):
        end = time.time() + seconds
        while time.time() < end:
            app.root.update()
            time.sleep(0.02)

    from loge2 import inject

    pump(1.5)
    first = app.hotkey_var.get()
    check("initial hotkey live", app._hk_stop is not None and not app._hk_stop.is_set())

    # Switch to a different combo and make sure the old one is dead.
    new_combo = "ctrl+alt+j"
    app.hotkey_var.set(new_combo)
    app.reload_hotkeys()
    pump(2.0)
    check("reloaded hotkey live", app._hk_stop is not None and not app._hk_stop.is_set(),
          "stop event set after reload")

    inject.combo(new_combo)
    pump(2.5)
    check("new hotkey fires", len(shown) == 1, f"shown={len(shown)}")

    # The old combo must no longer trigger anything.
    before = len(shown)
    inject.combo(first)
    pump(2.0)
    check("old hotkey released", len(shown) == before, f"shown={len(shown)}")

    # Disabling must also stop it.
    app.hotkey_enabled_var.set(False)
    app.reload_hotkeys()
    pump(1.0)
    before = len(shown)
    inject.combo(new_combo)
    pump(2.0)
    check("disabled hotkey does nothing", len(shown) == before, f"shown={len(shown)}")

    app.quit_app()

    print()
    if failures:
        print(f"{len(failures)} FAILURE(S): {failures}")
        return 1
    print("hotkey reload checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
