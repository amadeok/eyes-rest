"""Live overlay test: triggers a real 2 s remote-style break, then verifies cleanup.

Run: python selftest_overlay.py
The screen will go black for ~2 seconds -- that is the feature working.
"""

import os
import socket
import sys
import tempfile
import time
import tkinter as tk

_settings = os.path.join(tempfile.gettempdir(), f"eye_rest_test_overlay_{os.getpid()}.json")
if os.path.exists(_settings):
    os.remove(_settings)
os.environ["EYE_REST_SETTINGS"] = _settings

import rest_eyes2
import net_sync

failures = []


def check(name, condition, detail=""):
    print(f"  {'PASS' if condition else 'FAIL'}  {name} {'' if condition else detail}")
    if not condition:
        failures.append(name)


def free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def main():
    original_mainloop = tk.Tk.mainloop

    def fake_mainloop(self, *args, **kwargs):
        self.after(30_000, self.quit)
        original_mainloop(self, *args, **kwargs)

    tk.Tk.mainloop = fake_mainloop

    app = rest_eyes2.EyeRestApp(listen_only=True, sync_default=False)

    def pump(seconds):
        end = time.time() + seconds
        while time.time() < end:
            app.root.update()
            time.sleep(0.02)

    # Real overlay, input blocking off so the test cannot lock the machine.
    app.block_var.set(False)
    pump(0.2)

    started = time.time()
    app.request_break(2.0, "remote")
    # _main_loop runs in a background thread and will show the real overlay.
    pump(3.5)
    elapsed = time.time() - started

    check("overlay auto-closed", elapsed < 4.5, f"elapsed={elapsed:.1f}s")
    check("popup_shown cleared", not app.popup_shown.is_set())
    check("no break still active", not app._break_active)
    check("current break reset", app._current_break is None)
    check("stats counted the break", app.popup_count == 1, f"count={app.popup_count}")
    check("rest time accumulated", app.total_break_time == 2.0, f"{app.total_break_time}")

    # Tk must still be healthy after creating/destroying overlay roots.
    try:
        app.root.update()
        healthy = True
    except Exception as e:
        healthy = False
        print(f"    tk error: {e}")
    check("tk still healthy", healthy)

    # A second break must work too (roots are recreated each time).
    app.request_break(1.0, "remote")
    pump(2.5)
    check("second break works", app.popup_count == 2, f"count={app.popup_count}")

    app.quit_app()

    print()
    if failures:
        print(f"{len(failures)} FAILURE(S): {failures}")
        return 1
    print("overlay checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())