"""Cross-machine test: listens here, prints every break that arrives.

Run on THIS pc, then fire a break from the laptop (see remote_send.py).
"""

import time
import sys

import net_sync


def main():
    received = []

    def on_break(remaining, kind, break_id, host):
        received.append((remaining, kind, break_id, host))
        print(f"  >>> BREAK from {host}: {remaining:.0f}s kind={kind} id={break_id[:8]}", flush=True)

    def on_end(break_id):
        print(f"  >>> END {break_id[:8]}", flush=True)

    node = net_sync.SyncNode(on_break=on_break, on_end=on_end,
                             state_provider=lambda: {"paused": False, "rem": 300, "bid": None,
                                                     "rem_break": 0})
    node.start()
    print(f"listening on {node.group}:{node.port} err={node.last_error}", flush=True)

    deadline = time.time() + float(sys.argv[1] if len(sys.argv) > 1 else 45)
    while time.time() < deadline:
        time.sleep(1.0)
        peers = node.online_peers()
        if peers:
            print(f"  peers online: {[p['host'] for p in peers]}", flush=True)
    node.stop()
    print(f"total breaks received: {len(received)}", flush=True)
    return 0 if received else 1


if __name__ == "__main__":
    sys.exit(main())
