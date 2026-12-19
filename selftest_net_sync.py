"""Headless checks for net_sync.py -- run: python selftest_net_sync.py"""

import socket
import sys
import time
import threading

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
    port = s.getsockname()[1]
    s.close()
    return port


def test_parse_peer():
    print("parse_peer")
    check("bare ip", net_sync.parse_peer("192.168.1.5") == ("192.168.1.5", net_sync.DEFAULT_PORT))
    check("ip:port", net_sync.parse_peer("192.168.1.5:1234") == ("192.168.1.5", 1234))
    check("hostname", net_sync.parse_peer("laptop") == ("laptop", net_sync.DEFAULT_PORT))
    check("empty", net_sync.parse_peer("   ") is None)


def test_two_nodes(secret=""):
    print(f"two nodes, unicast (secret={secret!r})")
    port_a = free_port()
    port_b = free_port()

    got_a, got_b, ended_b = [], [], []
    a = net_sync.SyncNode(on_break=lambda *args: got_a.append(args),
                          secret=secret, multicast=False, port=port_a,
                          peers=[f"127.0.0.1:{port_b}"])
    b = net_sync.SyncNode(on_break=lambda *args: got_b.append(args),
                          on_end=lambda bid: ended_b.append(bid),
                          secret=secret, multicast=False, port=port_b,
                          peers=[f"127.0.0.1:{port_a}"])
    a.start()
    b.start()
    time.sleep(0.4)

    break_id = a.announce_break(20, "manual")
    time.sleep(0.5)
    check("peer received exactly one break", len(got_b) == 1, f"got {got_b}")
    if got_b:
        remaining, kind, received_id, host = got_b[0]
        check("remaining ~ duration", 18 <= remaining <= 20.5, f"remaining={remaining}")
        check("kind preserved", kind == "manual", f"kind={kind}")
        check("break id preserved", received_id == break_id)
    check("sender did not echo itself", got_a == [], f"got {got_a}")

    # Re-announcing the same id must not stack breaks.
    a._send("break", id=break_id, dur=20, rem=20, kind="manual")
    time.sleep(0.4)
    check("duplicate id ignored", len(got_b) == 1, f"got {len(got_b)}")

    # Extending a running break must reach the peer...
    extended_b = []
    b.on_extend = lambda bid, secs: extended_b.append((bid, secs))
    a.announce_extend(break_id, 7)
    time.sleep(0.4)
    check("extend forwarded", extended_b == [(break_id, 7.0)], f"extended={extended_b}")

    # ...and the same packet arriving twice (multicast + unicast) applies once.
    a._send("extend", id=break_id, add=5, eid="same-eid")
    a._send("extend", id=break_id, add=5, eid="same-eid")
    time.sleep(0.4)
    check("duplicate extend applied once",
          extended_b == [(break_id, 7.0), (break_id, 5.0)], f"extended={extended_b}")

    a.announce_end(break_id)
    time.sleep(0.4)
    check("end forwarded", ended_b == [break_id], f"ended={ended_b}")

    # Presence / peer list
    time.sleep(0.2)
    peers_b = b.online_peers()
    check("peer listed as online", len(peers_b) == 1, f"peers={peers_b}")

    a.stop()
    b.stop()

    if secret:
        # Wrong secret must be dropped entirely.
        port_c, port_d = free_port(), free_port()
        got_d = []
        c = net_sync.SyncNode(secret="good", multicast=False, port=port_c,
                              peers=[f"127.0.0.1:{port_d}"])
        d = net_sync.SyncNode(secret="bad", on_break=lambda *a: got_d.append(a),
                              multicast=False, port=port_d,
                              peers=[f"127.0.0.1:{port_c}"])
        c.start(); d.start()
        time.sleep(0.3)
        c.announce_break(10, "auto")
        time.sleep(0.5)
        check("wrong secret rejected", got_d == [], f"got {got_d}")
        c.stop(); d.stop()


def test_multicast():
    print("multicast loopback (shared port, as on a real LAN)")
    port = free_port()
    got = []
    node = net_sync.SyncNode(on_break=lambda *a: got.append(a), port=port,
                             multicast=True, reuse_port=True)
    node.start()
    if node.last_error:
        print(f"  SKIP  multicast unavailable here ({node.last_error})")
        node.stop()
        return
    # Both instances must share the port: that is the multicast channel.
    peer = net_sync.SyncNode(port=port, multicast=True, reuse_port=True)
    peer.start()
    if peer.last_error:
        print(f"  SKIP  second multicast node failed ({peer.last_error})")
        node.stop(); peer.stop()
        return
    time.sleep(0.5)
    peer.announce_break(15, "auto")
    time.sleep(0.7)
    check("multicast break received", len(got) >= 1, f"got {got}")
    node.stop()
    peer.stop()


def test_rx_survives_unreachable_peer():
    print("receiver survives an offline/unreachable peer")
    port = free_port()
    dead_port = free_port()
    got = []
    node = net_sync.SyncNode(on_break=lambda *a: got.append(a), multicast=False,
                             port=port, peers=[f"127.0.0.1:{dead_port}"])
    node.start()
    time.sleep(0.8)  # the hello send to dead_port triggers ICMP port unreachable
    sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    message = {"v": 1, "t": "break", "inst": "rawsender", "host": "raw",
               "id": "raw-1", "dur": 2, "rem": 2, "kind": "manual"}
    import json
    sender.sendto(json.dumps(message).encode("utf-8"), ("127.0.0.1", port))
    time.sleep(0.6)
    sender.close()
    check("break received after unreachable peer", len(got) == 1, f"got={got}")
    node.stop()


def test_late_join():
    print("late join via state heartbeat")
    port_a, port_b = free_port(), free_port()
    got_b = []
    a = net_sync.SyncNode(multicast=False, port=port_a, peers=[f"127.0.0.1:{port_b}"],
                          state_provider=lambda: {"paused": False, "bid": "abc123",
                                                  "rem_break": 12.0, "rem": 100})
    b = net_sync.SyncNode(on_break=lambda *args: got_b.append(args),
                          multicast=False, port=port_b, peers=[f"127.0.0.1:{port_a}"])
    a.start(); b.start()
    time.sleep(6.0)  # wait for at least one heartbeat
    check("joined ongoing break", len(got_b) == 1, f"got {got_b}")
    if got_b:
        check("remaining taken from heartbeat", 5 <= got_b[0][0] <= 12.5, f"{got_b[0][0]}")
    a.stop(); b.stop()


def main():
    test_parse_peer()
    test_two_nodes()
    test_two_nodes(secret="s3cret")
    test_multicast()
    test_rx_survives_unreachable_peer()
    test_late_join()
    print()
    if failures:
        print(f"{len(failures)} FAILURE(S): {failures}")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
