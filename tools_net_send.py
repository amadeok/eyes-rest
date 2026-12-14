"""Cross-machine test helper: repeats breaks so timing jitter cannot hide them.

Usage: python tools_net_send.py [duration] [kind] [repeats] [interval]
"""

import sys
import time

import net_sync


def main():
    duration = float(sys.argv[1]) if len(sys.argv) > 1 else 3.0
    kind = sys.argv[2] if len(sys.argv) > 2 else "auto"
    repeats = int(sys.argv[3]) if len(sys.argv) > 3 else 1
    interval = float(sys.argv[4]) if len(sys.argv) > 4 else 3.0

    node = net_sync.SyncNode()
    node.start()
    print(f"sending {duration}s '{kind}' x{repeats} via {node.group}:{node.port} "
          f"(err={node.last_error})", flush=True)
    for i in range(repeats):
        break_id = node.announce_break(duration, kind)
        print(f"  sent {i + 1}/{repeats} id={break_id[:8]}", flush=True)
        if i + 1 < repeats:
            time.sleep(interval)
    time.sleep(0.5)
    node.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
