"""End-to-end wiring test for EyeRestApp: hotkey/network -> break queue -> overlay.

Stubs show_popup so no real black window appears and no input is blocked.
Run: python selftest_app.py
"""

import os
import socket
import sys
import tempfile
import time
import tkinter as tk

# Fresh settings file per run (see selftest_hotkey_reload.py for the reason).
_settings = os.path.join(tempfile.gettempdir(), f"eye_rest_test_app_{os.getpid()}.json")
if os.path.exists(_settings):
    os.remove(_settings)
os.environ["EYE_REST_SETTINGS"] = _settings

import rest_eyes2
import net_sync

failures = []


def check(name, condition, detail=""):
    if condition:
        print(f"  PASS  {name}")
    else:
        print(f"  FAIL  {name} {detail}")
        failures.append(name)


def free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def main():
    port = free_port()
    shown = []

    original_mainloop = tk.Tk.mainloop

    def fake_mainloop(self, *args, **kwargs):
        self.after(60_000, self.quit)
        original_mainloop(self, *args, **kwargs)

    tk.Tk.mainloop = fake_mainloop

    app = rest_eyes2.EyeRestApp(listen_only=True)

    # Replace the real overlay with a recorder.
    def fake_show_popup(window, duration=None, block_input=None):
        shown.append({"duration": duration, "block_input": block_input,
                      "at": time.time()})
        app._end_break_id = None

    app.show_popup = fake_show_popup

    # Point the running sync node at a test port so we control it.
    app._sync.stop()
    test_port = port
    node = net_sync.SyncNode(
        on_break=app._on_remote_break,
        on_end=app._on_remote_end,
        state_provider=app._sync_state,
        port=test_port,
        peers=[],
        multicast=False,
    )
    node.start()
    app._sync = node
    check("sync node started", node.running(), node.last_error)

    def pump(seconds):
        """Run the Tk event loop so `after` callbacks and the UI thread work."""
        end = time.time() + seconds
        while time.time() < end:
            app.root.update()
            time.sleep(0.02)

    # 1) Manual break through the public button path.
    app.manual_duration_var.set(3)
    pump(0.2)
    app.break_now()
    pump(1.2)
    check("manual break shown", len(shown) == 1, f"shown={shown}")
    if shown:
        check("manual used manual duration", abs(shown[0]["duration"] - 3) < 0.01,
              f"{shown[0]['duration']}")

    # 2) Interval reset after a break.
    gap = time.time() - app.last_popup_time
    check("interval restarted after break", gap < 2.0, f"gap={gap}")

    # 3) Remote break arrives over the wire and is not re-broadcast.
    pump(0.5)
    peer = net_sync.SyncNode(port=free_port(), multicast=False,
                             peers=[f"127.0.0.1:{test_port}"])
    peer.start()
    time.sleep(0.3)
    peer.announce_break(2, "auto")
    pump(1.5)
    check("remote break shown", len(shown) == 2, f"shown={len(shown)}")
    if len(shown) >= 2:
        check("remote duration honoured", abs(shown[1]["duration"] - 2) < 0.5,
              f"{shown[1]['duration']}")
        check("remote uses remote_block setting",
              shown[1]["block_input"] == app._remote_block,
              f"{shown[1]['block_input']} vs {app._remote_block}")

    # 4) Duplicate packets must not stack breaks.
    dup_id = "dup-test-id"
    for _ in range(3):
        peer._send("break", id=dup_id, dur=2, rem=2, kind="auto")
        time.sleep(0.1)
    pump(1.0)
    check("duplicates collapse to one break", len(shown) == 3, f"shown={len(shown)}")

    # 5) Paused node ignores remote breaks.
    while app._break_active or app._pending_break is not None:
        pump(0.2)
    app.paused = True
    before = len(shown)
    peer.announce_break(2, "auto")
    pump(1.2)
    check("paused ignores remote break", len(shown) == before, f"shown={len(shown)}")
    app.paused = False

    # 6) Hotkey path queues a break without touching Tk.
    while app._break_active or app._pending_break is not None:
        pump(0.2)
    before = len(shown)
    app._hotkey_break_now()
    pump(1.0)
    check("hotkey queues a break", len(shown) == before + 1, f"shown={len(shown)}")

    # 7) Peer presence is reported.
    peers = node.online_peers()
    check("peer visible to UI", len(peers) >= 1, f"{peers}")

    peer.stop()
    node.stop()
    app.quit_app()

    print()
    if failures:
        print(f"{len(failures)} FAILURE(S): {failures}")
        return 1
    print("all app checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
