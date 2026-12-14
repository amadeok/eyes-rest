"""Full integration: the real app listens on the LAN; a break is fired externally.

Run: python selftest_lan_app.py
While it runs, fire a break from the other PC:
    python tools_net_send.py 3 auto
"""

import os
import sys
import tempfile
import time
import tkinter as tk

_settings = os.path.join(tempfile.gettempdir(), f"eye_rest_test_lan_{os.getpid()}.json")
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
    # Do NOT enter the real Tk loop: the test drives it with root.update().
    # (Calling the real mainloop here would block the constructor until the
    # timeout and let the app's own scheduler run behind the test's back.)
    def fake_mainloop(self, *args, **kwargs):
        return None

    tk.Tk.mainloop = fake_mainloop

    # listen_only: this test drives breaks from the network, so the local
    # scheduler must not fire its own (it would win and suppress the remote one).
    app = rest_eyes2.EyeRestApp(sync_default=True, listen_only=True)
    app.block_var.set(False)
    app.remote_block_var.set(False)

    shown = []
    real_show = app.show_popup
    print(f"  app id={id(app)} show_popup={real_show}", flush=True)

    def record_show(window, duration=None, block_input=None):
        print(f"  record_show called duration={duration} block={block_input}", flush=True)
        shown.append((duration, block_input))
        real_show(window, duration=duration, block_input=block_input)

    app.show_popup = record_show

    def pump(seconds):
        end = time.time() + seconds
        while time.time() < end:
            app.root.update()
            time.sleep(0.02)

    # Trace every break request so a lost request is visible.
    original_request = app.request_break

    def traced_request(duration, kind="manual", break_id=None):
        result = original_request(duration, kind, break_id)
        print(f"  request_break({duration}, {kind}) -> {result}", flush=True)
        return result

    app.request_break = traced_request

    pump(1.0)
    check("sync running", app._sync is not None and app._sync.running(),
          f"{app._sync.last_error if app._sync else 'no node'}")
    if app._sync:
        print(f"  listening on {app._sync.group}:{app._sync.port}")

    # Peers announce themselves on start; check presence while they are fresh.
    print("  waiting for peer discovery ...")
    peer_deadline = time.time() + 15
    while time.time() < peer_deadline and not (app._sync and app._sync.online_peers()):
        pump(0.3)
    peers = app._sync.online_peers() if app._sync else []
    check("peer discovered", len(peers) >= 1, f"{peers}")

    print("  waiting 40 s for a break from the network ...")
    deadline = time.time() + 40
    while time.time() < deadline and not shown:
        pump(0.3)

    check("remote break displayed", len(shown) >= 1, f"shown={shown}")
    if shown:
        check("remote break did not block input", shown[0][1] is False, f"{shown[0]}")

    app.quit_app()

    print()
    if failures:
        print(f"{len(failures)} FAILURE(S): {failures}")
        return 1
    print("lan integration passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())