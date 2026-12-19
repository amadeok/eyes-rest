"""LAN synchronisation for eye-rest.

Stdlib only (no new dependencies).  Every running instance listens on the same
UDP port -- via a multicast group *and* an optional list of unicast peers -- and
broadcasts break requests, so a break started on any PC blacks out every PC on
the network.

Messages are small JSON documents::

    {"v": 1, "t": "hello", "inst": "<per-process uuid>", "host": "PC-NAME"}
    {"v": 1, "t": "break", "id": "<uuid>", "dur": 20.0, "rem": 20.0, "kind": "auto"}
    {"v": 1, "t": "extend", "id": "<uuid>", "add": 20.0, "eid": "<uuid>"}
    {"v": 1, "t": "end",   "id": "<uuid>"}
    {"v": 1, "t": "state", "paused": false, "rem": 312.0, "bid": null, "rem_break": 0.0}

Notes on the design:

* ``inst`` identifies the sender so a node ignores its own packets (multicast
  loops them back).
* ``rem`` carries *remaining* seconds rather than an absolute timestamp, so a
  clock difference between machines cannot skew a break.
* ``state`` doubles as a presence heartbeat and as a way for a PC that boots in
  the middle of a break to join it.
* Break ids are de-duplicated for ``SEEN_TTL`` seconds, so retransmits and
  repeated heartbeats never stack breaks.
"""

from __future__ import annotations

import hmac
import json
import os
import socket
import struct
import threading
import time
import uuid

PROTOCOL_VERSION = 1
DEFAULT_GROUP = "239.255.42.99"
DEFAULT_PORT = 50505

HEARTBEAT = 5.0        # seconds between presence/state packets
PEER_TIMEOUT = 30.0    # a peer is "online" if seen this recently
SEEN_TTL = 900.0       # how long a break id stays de-duplicated


def _now():
    return time.time()


def _num(value, default=None):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def parse_peer(text, default_port=DEFAULT_PORT):
    """Turn ``"1.2.3.4"`` / ``"1.2.3.4:50505"`` / ``"host:50505"`` into a tuple."""
    text = str(text).strip()
    if not text:
        return None
    if text.startswith("[") and "]" in text:          # [::1]:port -- not used, but harmless
        return None
    if ":" in text:
        host, _, port = text.rpartition(":")
        if port.isdigit():
            return (host.strip(), int(port))
    return (text, int(default_port))


class SyncNode:
    """Sends and receives break announcements on the local network.

    Callbacks are invoked from the receiver thread, so they must not touch
    Tk widgets directly; hand work over to the UI thread instead.
    """

    def __init__(self, on_break=None, on_end=None, on_extend=None, state_provider=None,
                 group=DEFAULT_GROUP, port=DEFAULT_PORT, peers=(),
                 secret="", multicast=True, host=None, logger=print,
                 reuse_port=False):
        self.on_break = on_break
        self.on_end = on_end
        self.on_extend = on_extend
        self.state_provider = state_provider
        self.group = group or DEFAULT_GROUP
        self.port = int(port)
        self.secret = secret or ""
        self.multicast = bool(multicast)
        self.host = host or socket.gethostname()
        self.logger = logger
        # On Windows SO_REUSEADDR lets a *second* process bind the same port,
        # and the OS then delivers datagrams to only one of them -- a stale
        # instance would silently swallow every packet.  Keep it off in
        # production so a duplicate launch fails loudly; tests that need two
        # nodes on one host opt in explicitly.
        self.reuse_port = bool(reuse_port)

        self.inst = uuid.uuid4().hex
        self.targets = [p for p in (parse_peer(x, self.port) for x in (peers or [])) if p]

        self.last_error = None
        self._sock = None
        self._out = None
        self._stop = threading.Event()
        self._threads = []
        self._lock = threading.RLock()
        self._seen = {}
        self._peer_state = {}

    # ------------------------------------------------------------------ setup

    def start(self):
        """Bind the socket and start the receiver/heartbeat threads.

        Never raises: if the port cannot be bound the node stays inert and
        records the reason in :attr:`last_error`, so the app keeps working
        locally.
        """
        if self._sock is not None:
            return self

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        if self.reuse_port:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("", self.port))
        except OSError as exc:
            sock.close()
            if getattr(exc, "winerror", None) == 10048 or getattr(exc, "errno", None) in (10048, 48) \
                    or "in use" in str(exc).lower():
                self.last_error = (f"UDP port {self.port} is already in use - is another "
                                   f"eye-rest instance running?")
            else:
                self.last_error = f"UDP port {self.port} unavailable ({exc})"
            # Still allow *sending*: an ephemeral socket can broadcast to
            # multicast and to the configured peers even if this machine cannot
            # listen on the shared port (another instance already owns it).
            try:
                out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
                out.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
                self._out = out
                self._send("hello")
            except OSError as send_exc:
                self.last_error += f"; send unavailable ({send_exc})"
            return self

        if self.multicast:
            try:
                mreq = struct.pack("4sl", socket.inet_aton(self.group), socket.INADDR_ANY)
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
            except OSError as exc:
                # Multicast is only a convenience; unicast peers still work.
                self.last_error = f"multicast unavailable ({exc})"

        sock.settimeout(0.5)
        self._sock = sock
        self._out = sock
        self._stop.clear()
        self._threads = [
            threading.Thread(target=self._rx_loop, daemon=True, name="eye-rest-sync-rx"),
            threading.Thread(target=self._heartbeat_loop, daemon=True, name="eye-rest-sync-hb"),
        ]
        for thread in self._threads:
            thread.start()

        self._send("hello")
        return self

    def stop(self, timeout=2.0):
        self._stop.set()
        with self._lock:
            sock, self._sock = self._sock, None
            out, self._out = getattr(self, "_out", None), None
        for extra in {id(sock): sock, id(out): out}.values():
            if extra is None or extra is sock:
                continue
            try:
                extra.close()
            except OSError:
                pass
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        for thread in self._threads:
            if thread is threading.current_thread():
                continue
            try:
                thread.join(timeout=timeout)
            except RuntimeError:
                pass
        self._threads = []

    def running(self):
        """True when this node is listening for incoming breaks."""
        with self._lock:
            return self._sock is not None and not self._stop.is_set()

    def can_send(self):
        with self._lock:
            return self._out is not None

    # --------------------------------------------------------------- outgoing

    def announce_break(self, duration, kind="auto", break_id=None):
        """Broadcast a break and return its id (also used for de-duplication)."""
        break_id = break_id or uuid.uuid4().hex
        duration = max(1.0, float(duration))
        with self._lock:
            self._seen[break_id] = _now()
        self._send("break", id=break_id, dur=duration, rem=duration, kind=kind)
        return break_id

    def announce_extend(self, break_id, seconds):
        """Tell peers that the running break lasts ``seconds`` longer.

        ``eid`` makes the packet idempotent: with both multicast and unicast
        peers configured the same PC can receive it twice.
        """
        seconds = max(0.0, float(seconds or 0))
        if break_id and seconds > 0:
            self._send("extend", id=break_id, add=seconds, eid=uuid.uuid4().hex)

    def announce_end(self, break_id):
        if break_id:
            self._send("end", id=break_id)

    def _is_seen(self, break_id):
        with self._lock:
            return break_id in self._seen

    def _mark_seen(self, break_id):
        with self._lock:
            self._seen[break_id] = _now()

    def _send(self, msg_type, **fields):
        with self._lock:
            sock = self._out
        if sock is None:
            return
        message = {"v": PROTOCOL_VERSION, "t": msg_type, "inst": self.inst, "host": self.host}
        if self.secret:
            message["secret"] = self.secret
        message.update(fields)
        try:
            payload = json.dumps(message, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError) as exc:
            self.last_error = f"cannot encode {msg_type} packet ({exc})"
            return

        destinations = []
        if self.multicast:
            destinations.append((self.group, self.port))
        destinations.extend(self.targets)
        for destination in destinations:
            try:
                sock.sendto(payload, destination)
            except OSError as exc:
                self.last_error = f"send to {destination[0]}:{destination[1]} failed ({exc})"

    # ---------------------------------------------------------------- receive

    def _rx_loop(self):
        debug = bool(os.environ.get("EYE_REST_SYNC_DEBUG"))
        while not self._stop.is_set():
            sock = self._sock
            if sock is None:
                return
            try:
                data, address = sock.recvfrom(8192)
            except socket.timeout:
                continue
            except OSError as exc:
                # On Windows an ICMP "port unreachable" answered to an earlier
                # sendto (e.g. a configured peer that is currently offline or
                # not started yet) surfaces here as WSAECONNRESET (10054).
                # The socket is still valid, so keep listening: returning here
                # used to kill the receiver thread for good and silently stop
                # all incoming LAN breaks.
                if self._stop.is_set() or self._sock is None:
                    return
                if debug:
                    self.logger(f"[sync] recv error ignored: {exc}")
                time.sleep(0.02)
                continue
            if debug:
                self.logger(f"[sync] raw <- {address[0]}: {data[:120]!r}")
            try:
                message = json.loads(data.decode("utf-8", "replace"))
            except (ValueError, UnicodeDecodeError):
                continue
            try:
                self._handle(message, address[0])
            except Exception as exc:                      # never kill the thread
                self.logger(f"[sync] bad packet: {exc}")

    def _handle(self, message, ip):
        if not isinstance(message, dict) or message.get("v") != PROTOCOL_VERSION:
            return
        if message.get("inst") == self.inst:               # our own multicast echo
            return
        if self.secret and not hmac.compare_digest(str(message.get("secret", "")), self.secret):
            return

        peer = self._peer_state.setdefault(ip, {"host": ip, "last_seen": 0.0, "paused": False})
        with self._lock:
            peer["host"] = str(message.get("host") or peer["host"] or ip)
            peer["last_seen"] = _now()

        kind = message.get("t")

        if kind == "break":
            break_id = str(message.get("id") or "")
            if not break_id or self._is_seen(break_id):
                return
            remaining = _num(message.get("rem"), _num(message.get("dur")))
            if not remaining or remaining <= 0:
                return
            self._mark_seen(break_id)
            if self.on_break:
                self.on_break(float(remaining), str(message.get("kind") or "remote"),
                              break_id, peer["host"])

        elif kind == "extend":
            break_id = str(message.get("id") or "")
            ext_id = str(message.get("eid") or "")
            if not break_id or not ext_id or self._is_seen("ext:" + ext_id):
                return
            self._mark_seen("ext:" + ext_id)
            extra = _num(message.get("add"), 0.0)
            if extra and extra > 0 and self.on_extend:
                self.on_extend(break_id, float(extra))

        elif kind == "end":
            break_id = str(message.get("id") or "")
            if break_id and self.on_end:
                self.on_end(break_id)

        elif kind == "state":
            peer["paused"] = bool(message.get("paused"))
            break_id = message.get("bid")
            remaining = _num(message.get("rem_break"), 0.0)
            # Joined late (e.g. this PC booted mid-break) -> catch up.
            if break_id and not self._is_seen(str(break_id)) and remaining and remaining > 3:
                self._mark_seen(str(break_id))
                if self.on_break:
                    self.on_break(float(remaining), "remote", str(break_id), peer["host"])

    def _heartbeat_loop(self):
        while not self._stop.wait(HEARTBEAT):
            state = {}
            if self.state_provider:
                try:
                    state = dict(self.state_provider() or {})
                except Exception as exc:
                    self.logger(f"[sync] state provider failed: {exc}")
                    state = {}
            self._send(
                "state",
                paused=bool(state.get("paused")),
                rem=float(state.get("rem") or 0.0),
                bid=state.get("bid"),
                rem_break=float(state.get("rem_break") or 0.0),
            )
            self._purge()

    def _purge(self):
        peer_cutoff = _now() - PEER_TIMEOUT
        seen_cutoff = _now() - SEEN_TTL
        with self._lock:
            for ip in [ip for ip, info in self._peer_state.items() if info["last_seen"] < peer_cutoff]:
                self._peer_state.pop(ip, None)
            for break_id in [b for b, seen_at in self._seen.items() if seen_at < seen_cutoff]:
                self._seen.pop(break_id, None)

    # ----------------------------------------------------------------- status

    def online_peers(self):
        cutoff = _now() - PEER_TIMEOUT
        with self._lock:
            return [
                {"ip": ip, **info}
                for ip, info in sorted(self._peer_state.items())
                if info["last_seen"] >= cutoff
            ]
