"""Opt-in, byte-transparent TCP capture upstream of REcom. Standard library only."""
from __future__ import annotations

import argparse
import base64
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import ipaddress
import json
from pathlib import Path
import re
import socket
import threading
import time
import uuid

from display_publisher import DisplayPublisher

KL = timezone(timedelta(hours=8))
SCHEMA = "recom-upstream-v1"
CHUNK_SIZE = 65536


def timestamp():
    return datetime.now(KL).isoformat(timespec="microseconds")


def endpoint(value, loopback=False, allow_zero=False):
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError("Endpoints must be [IPv4 address, port]")
    host, port = value
    if not isinstance(host, str):
        raise ValueError("Use a numeric IPv4 address string")
    addr = ipaddress.IPv4Address(host)
    if loopback and not addr.is_loopback:
        raise ValueError("Listeners must be loopback-only; remote clients are not allowed")
    if not loopback and (addr.is_unspecified or addr.is_multicast or str(addr) == "255.255.255.255"):
        raise ValueError("Upstream must be a unicast IPv4 address")
    if type(port) is not int or not (0 if allow_zero else 1) <= port <= 65535:
        raise ValueError("Invalid endpoint port")
    return str(addr), port


@dataclass(frozen=True)
class Route:
    name: str
    listen: tuple[str, int]
    upstream: tuple[str, int]


def read_config(path):
    path = Path(path).resolve()
    cfg = json.loads(path.read_text(encoding="utf-8-sig"))
    entries = cfg["routes"]
    if not isinstance(entries, list) or not 1 <= len(entries) <= 2:
        raise ValueError("Configure one or two upstream routes")
    routes = []
    for entry in entries:
        name = entry["name"]
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", name):
            raise ValueError("Use a short alphanumeric route name")
        routes.append(Route(name, endpoint(entry["listen"], True), endpoint(entry["upstream"])))
    if len({r.listen for r in routes}) != len(routes) or len({r.name for r in routes}) != len(routes):
        raise ValueError("Route names and listeners must be distinct")
    if any(r.upstream in {other.listen for other in routes} for r in routes):
        raise ValueError("An upstream must not point back into this proxy")
    for field, default, low, high in (
        ("segment_mib", 20, 1, 100), ("run_limit_mib", 200, 1, 2048),
        ("queue_mib", 8, 1, 64), ("queue_records", 4096, 16, 16384),
        ("connect_timeout_seconds", 5, 1, 30), ("status_seconds", 5, 1, 60),
    ):
        value = cfg.get(field, default)
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"{field} must be an integer between {low} and {high}")
        cfg[field] = value
    if cfg["run_limit_mib"] < cfg["segment_mib"]:
        raise ValueError("Run limit must be at least the segment size")
    cfg["log_directory"] = (path.parent / cfg.get("log_directory", "captures")).resolve()
    display = cfg.get("display_forward")
    cfg["display_forward"] = endpoint(display, True) if display is not None else None
    return cfg, routes


class Capture:
    """Bounded asynchronous logger. Full queue/disk/cap affects logging, not forwarding."""
    def __init__(self, root, *, segment_bytes=20*1024**2, limit_bytes=200*1024**2,
                 queue_bytes=8*1024**2, queue_records=4096):
        self.directory = Path(root) / (datetime.now(KL).strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:12])
        self.directory.mkdir(parents=True, exist_ok=False)
        self.segment_bytes, self.limit_bytes = segment_bytes, limit_bytes
        self.queue_bytes, self.queue_records = queue_bytes, queue_records
        self.cv = threading.Condition()
        self.items = deque()
        self.pending_bytes = self.pending_records = 0
        self.sequence = self.written_records = self.written_bytes = 0
        self.dropped_records = self.dropped_raw_bytes = 0
        self.disabled_reason = None
        self.closing = False
        self.thread = threading.Thread(target=self._worker, name="upstream-capture", daemon=True)
        self.thread.start()

    def offer(self, event, raw=None):
        # Payload is immutable bytes from recv. Base64/JSON work occurs off the network path.
        estimate = 2048 + (0 if raw is None else 4*((len(raw)+2)//3))
        with self.cv:
            self.sequence += 1
            if (self.closing or self.disabled_reason or self.pending_records >= self.queue_records
                    or self.pending_bytes + estimate > self.queue_bytes):
                self.dropped_records += 1
                self.dropped_raw_bytes += len(raw) if raw is not None else 0
                return False
            record = dict(event, schema=SCHEMA, capture_sequence=self.sequence,
                          received_at=timestamp())
            self.items.append((record, raw, estimate))
            self.pending_bytes += estimate
            self.pending_records += 1
            self.cv.notify()
            return True

    def status(self):
        with self.cv:
            return dict(written_records=self.written_records, written_bytes=self.written_bytes,
                        pending_records=self.pending_records, dropped_records=self.dropped_records,
                        dropped_raw_bytes=self.dropped_raw_bytes, disabled_reason=self.disabled_reason)

    def _write_line(self, handle, line):
        # Buffered file.write returns the full length or raises; short writes are failures.
        if handle.write(line) != len(line):
            raise OSError("Short capture write")

    def _worker(self):
        handle = None
        segment = segment_size = 0
        last_flush = time.monotonic()
        try:
            while True:
                with self.cv:
                    if not self.items and not self.closing:
                        self.cv.wait(0.25)
                    if not self.items:
                        if self.closing:
                            break
                        item = None
                    else:
                        item = self.items.popleft()
                if item is None:
                    if handle is not None:
                        try:
                            handle.flush()
                        except OSError as exc:
                            with self.cv:
                                self.disabled_reason = f"disk error: {exc}"
                            try:
                                handle.close()
                            except OSError:
                                pass
                            handle = None
                    continue
                record, raw, estimate = item
                try:
                    if self.disabled_reason:
                        self._drop(raw)
                        continue
                    if raw is not None:
                        record["byte_count"] = len(raw)
                        record["raw_b64"] = base64.b64encode(raw).decode("ascii")
                    line = (json.dumps(record, separators=(",", ":"), ensure_ascii=True)+"\n").encode("ascii")
                    if self.written_bytes + len(line) > self.limit_bytes:
                        with self.cv:
                            self.disabled_reason = "run capture size limit reached"
                        self._drop(raw)
                        continue
                    if handle is None or segment_size + len(line) > self.segment_bytes:
                        if handle is not None:
                            handle.close()
                        segment += 1
                        handle = (self.directory / f"{segment:04d}.upstream.jsonl").open("xb", buffering=65536)
                        segment_size = 0
                    self._write_line(handle, line)
                    segment_size += len(line)
                    if time.monotonic() - last_flush >= 0.25:
                        handle.flush()
                        last_flush = time.monotonic()
                    with self.cv:
                        self.written_records += 1
                        self.written_bytes += len(line)
                except OSError as exc:
                    with self.cv:
                        self.disabled_reason = f"disk error: {exc}"
                    self._drop(raw)
                    if handle is not None:
                        try:
                            handle.close()
                        except OSError:
                            pass
                        handle = None
                finally:
                    with self.cv:
                        self.pending_records -= 1
                        self.pending_bytes -= estimate
                        self.cv.notify_all()
        finally:
            if handle is not None:
                try:
                    handle.close()
                except OSError as exc:
                    with self.cv:
                        self.disabled_reason = f"disk error on final flush: {exc}"

    def _drop(self, raw):
        with self.cv:
            self.dropped_records += 1
            self.dropped_raw_bytes += len(raw) if raw is not None else 0

    def close(self, timeout=10):
        with self.cv:
            self.closing = True
            self.cv.notify_all()
        self.thread.join(timeout)
        return not self.thread.is_alive()


def close_socket(sock):
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    sock.close()


class Session:
    def __init__(self, proxy, route, client):
        self.proxy, self.route, self.client = proxy, route, client
        self.upstream = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.session_id = uuid.uuid4().hex
        self.thread = threading.Thread(target=self.run, name=f"session-{route.name}", daemon=True)
        self.count_lock = threading.Lock()
        self.received = {"recom_to_tote": 0, "tote_to_recom": 0}
        self.forwarded = dict(self.received)
        self.error = None

    def event(self, kind, **fields):
        self.proxy.capture.offer(dict(kind=kind, session_id=self.session_id, route=self.route.name,
                                      listen=list(self.route.listen), upstream=list(self.route.upstream), **fields))

    def abort(self):
        close_socket(self.client)
        close_socket(self.upstream)

    def pump(self, source, target, direction):
        try:
            while not self.proxy.stop.is_set():
                raw = source.recv(CHUNK_SIZE)
                if not raw:
                    self.event("eof", direction=direction)
                    try:
                        target.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                    return
                with self.count_lock:
                    offset = self.received[direction]
                    self.received[direction] += len(raw)
                self.proxy.capture.offer(dict(kind="bytes", session_id=self.session_id,
                    route=self.route.name, direction=direction, offset=offset), raw)
                target.sendall(raw)
                with self.count_lock:
                    self.forwarded[direction] += len(raw)
                if direction == "tote_to_recom" and self.proxy.display:
                    # The tee is auxiliary. Even a failed decoder/publisher
                    # must not abort the existing REcom TCP connection.
                    try:
                        self.proxy.display.offer(self.session_id, offset, raw)
                    except Exception:
                        self.proxy.display_offer_errors += 1
        except OSError as exc:
            if not self.proxy.stop.is_set():
                with self.count_lock:
                    if self.error is None:
                        self.error = str(exc)
                self.event("forward_error", direction=direction, error=str(exc))
                self.proxy.record_error("forward", str(exc))
            self.abort()

    def run(self):
        try:
            self.event("accepted", client=list(self.client.getpeername()))
            self.upstream.settimeout(self.proxy.connect_timeout)
            self.upstream.connect(self.route.upstream)
            self.upstream.settimeout(None)
            self.upstream.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.event("connected", local_upstream=list(self.upstream.getsockname()))
            pumps = [threading.Thread(target=self.pump, args=args, daemon=True) for args in (
                (self.client, self.upstream, "recom_to_tote"),
                (self.upstream, self.client, "tote_to_recom"))]
            for thread in pumps:
                thread.start()
            for thread in pumps:
                thread.join()
        except OSError as exc:
            self.error = str(exc)
            self.event("connect_error", error=str(exc))
            if not self.proxy.stop.is_set():
                self.proxy.record_error("connect", str(exc))
        finally:
            self.abort()
            self.event("closed", received_bytes=self.received, forwarded_bytes=self.forwarded, error=self.error)
            with self.proxy.lock:
                if self.proxy.active.get(self.route.name) is self:
                    del self.proxy.active[self.route.name]


class Proxy:
    def __init__(self, routes, capture, connect_timeout=5, display=None):
        self.routes, self.capture, self.connect_timeout = routes, capture, connect_timeout
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.active = {}
        self.listeners = []
        self.threads = []
        self.bound_routes = []
        self.connect_errors = self.forward_errors = 0
        self.last_error = None
        self.display = display
        self.display_offer_errors = 0

    def record_error(self, kind, message):
        with self.lock:
            if kind == "connect":
                self.connect_errors += 1
            else:
                self.forward_errors += 1
            self.last_error = message

    def start(self):
        # Bind all listeners first. Never leave a half-configured proxy after bind failure.
        try:
            for route in self.routes:
                listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                self.listeners.append(listener)
                if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                listener.bind(route.listen)
                listener.listen(4)
                listener.settimeout(0.25)
                self.bound_routes.append(Route(route.name, listener.getsockname(), route.upstream))
        except Exception:
            for listener in self.listeners:
                listener.close()
            self.listeners.clear()
            self.bound_routes.clear()
            raise
        for listener, route in zip(self.listeners, self.bound_routes):
            thread = threading.Thread(target=self.accept, args=(listener, route), daemon=True)
            self.threads.append(thread)
            thread.start()

    def accept(self, listener, route):
        while not self.stop.is_set():
            try:
                client, address = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with self.lock:
                if self.stop.is_set() or route.name in self.active:
                    close_socket(client)
                    self.capture.offer(dict(kind="client_rejected", route=route.name, client=list(address),
                                            reason="stopping or route already has an active REcom session"))
                    continue
                session = Session(self, route, client)
                self.active[route.name] = session
                session.thread.start()

    def status(self):
        with self.lock:
            sessions = list(self.active.values())
            errors = dict(connect_errors=self.connect_errors, forward_errors=self.forward_errors,
                          last_error=self.last_error)
        received = forwarded = 0
        for session in sessions:
            with session.count_lock:
                received += sum(session.received.values())
                forwarded += sum(session.forwarded.values())
        return dict(active_sessions=len(sessions), session_received_bytes=received,
                    session_forwarded_bytes=forwarded, capture=self.capture.status(),
                    display=self.display.status() if self.display else None,
                    display_offer_errors=self.display_offer_errors, **errors)

    def close(self):
        self.stop.set()
        for listener in self.listeners:
            listener.close()
        # Join acceptors before taking the last session snapshot.
        for thread in self.threads:
            thread.join(2)
        with self.lock:
            sessions = list(self.active.values())
        for session in sessions:
            session.abort()
        for session in sessions:
            session.thread.join(self.connect_timeout+2)
        return all(not session.thread.is_alive() for session in sessions)


def prepare_config(source, destination, routes):
    """Produce a separate byte-preserving cfg; never modify original or replace output."""
    source, destination = Path(source).resolve(), Path(destination).resolve()
    if source == destination:
        raise ValueError("Output must be a NEW file, not the live configuration")
    data = source.read_bytes()
    lines = data.splitlines(keepends=True)
    section = b""
    seen = set()
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith(b"[") and stripped.endswith(b"]"):
            section = stripped.upper()
        if section != b"[PCTIP]":
            continue
        match = re.match(rb"(?i)^(\s*Server0([1-4])\s*=\s*)([^\r\n]*)(\r?\n)?$", line)
        if not match:
            continue
        number = int(match[2])
        if number in seen:
            raise ValueError("Duplicate Server entry; inspect configuration manually")
        seen.add(number)
        old = match[3].strip()
        if number > len(routes):
            if old not in (b"", b"0.0.0.0"):
                raise ValueError("An additional upstream is configured; do not silently bypass it")
            continue
        route = routes[number-1]
        expected_host = route.upstream[0].encode("ascii")
        expected_full = f"{route.upstream[0]}:{route.upstream[1]}".encode("ascii")
        if old != expected_full and not (old == expected_host and route.upstream[1] == 9999):
            raise ValueError(f"Server0{number} differs from configured upstream; original left untouched")
        new = f"{route.listen[0]}:{route.listen[1]}".encode("ascii")
        lines[index] = match[1] + new + (match[4] or b"")
    if not set(range(1, len(routes)+1)).issubset(seen):
        raise ValueError("Missing Server entry in [PCTIP]")
    # An explicit global ServerPort would make an IP-only source ambiguous.
    if re.search(rb"(?im)^\s*ServerPort\s*=", data):
        raise ValueError("Explicit ServerPort found; inspect configuration manually")
    with destination.open("xb") as handle:
        handle.write(b"".join(lines))


def summarize(directory):
    result = dict(files=0, records=0, malformed=0, stream_gaps=0,
                  sequence_gaps=0, recom_to_tote_bytes=0, tote_to_recom_bytes=0, errors=0,
                  orderly_stop=False, capture_incomplete=False)
    offsets = {}
    previous_sequence = 0
    for path in sorted(Path(directory).glob("*.upstream.jsonl")):
        result["files"] += 1
        with path.open("rb") as handle:
            for line in handle:
                try:
                    record = json.loads(line)
                    if record["schema"] != SCHEMA:
                        raise ValueError("Unknown schema")
                    sequence = record["capture_sequence"]
                    if sequence != previous_sequence+1:
                        result["sequence_gaps"] += 1
                    previous_sequence = sequence
                    if record["kind"] == "bytes":
                        raw = base64.b64decode(record["raw_b64"], validate=True)
                        direction = record["direction"]
                        if direction not in ("recom_to_tote", "tote_to_recom") or len(raw) != record["byte_count"]:
                            raise ValueError("Invalid payload metadata")
                        key = record["session_id"], direction
                        if record["offset"] != offsets.get(key, 0):
                            result["stream_gaps"] += 1
                        offsets[key] = record["offset"] + len(raw)
                        result[direction+"_bytes"] += len(raw)
                    elif record["kind"] == "closed":
                        for direction, received in record["received_bytes"].items():
                            if offsets.get((record["session_id"], direction), 0) != received:
                                result["stream_gaps"] += 1
                    elif record["kind"] == "run_stopped":
                        result["orderly_stop"] = bool(record["sessions_closed"])
                        state = record["capture"]
                        result["capture_incomplete"] |= bool(state["disabled_reason"] or state["dropped_records"])
                    if record["kind"] in ("connect_error", "forward_error", "client_rejected"):
                        result["errors"] += 1
                    result["records"] += 1
                except (ValueError, KeyError, TypeError, AttributeError):
                    result["malformed"] += 1
    result["capture_incomplete"] |= bool(not result["orderly_stop"] or result["malformed"]
        or result["stream_gaps"] or result["sequence_gaps"])
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("proxy_config.json"))
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="Validate/print settings; no listeners or upstream connections")
    run = sub.add_parser("run", help="Bind local listeners, capture and forward REcom connections")
    run.add_argument("--confirm-inline", action="store_true", required=True,
                     help="Acknowledge stopping this proxy while in use disconnects REcom")
    prep = sub.add_parser("prepare-config", help="Create a NEW opt-in REcom cfg, leaving original untouched")
    prep.add_argument("source", type=Path)
    prep.add_argument("destination", type=Path)
    summary = sub.add_parser("summary", help="Inspect one raw-capture run, without printing payloads")
    summary.add_argument("directory", type=Path)
    args = parser.parse_args()
    if args.command == "summary":
        print(json.dumps(summarize(args.directory), indent=2))
        return
    cfg, routes = read_config(args.config)
    if args.command == "prepare-config":
        prepare_config(args.source, args.destination, routes)
        print(f"NEW candidate only: {args.destination}. Live REcom settings have NOT changed.")
        return
    print("REcom UPSTREAM TCP capture (NOT the rendered recom.jsonl stream)")
    for route in routes:
        print(f"{route.name}: {route.listen[0]}:{route.listen[1]} -> {route.upstream[0]}:{route.upstream[1]}")
    print(f"Capture directory: {cfg['log_directory']} | cap: {cfg['run_limit_mib']} MiB/run")
    print(f"Our display tee: {cfg['display_forward'] or 'disabled'} (loopback only; independent of logging)")
    if args.command == "check":
        print("Validation only. No sockets opened; no upstream connections made.")
        return
    capture = Capture(cfg["log_directory"], segment_bytes=cfg["segment_mib"]*1024**2,
        limit_bytes=cfg["run_limit_mib"]*1024**2, queue_bytes=cfg["queue_mib"]*1024**2,
        queue_records=cfg["queue_records"])
    display = DisplayPublisher(cfg["display_forward"]) if cfg["display_forward"] else None
    proxy = Proxy(routes, capture, cfg["connect_timeout_seconds"], display=display)
    try:
        proxy.start()
        capture.offer(dict(kind="run_started", routes=[dict(name=r.name, listen=r.listen, upstream=r.upstream) for r in routes]))
        print(f"Listening. Run folder: {capture.directory}")
        print("No upstream connection until REcom connects. Restore/stop REcom BEFORE stopping this proxy.")
        print("If logging fills/fails, forwarding continues and CAPTURE INCOMPLETE is reported.")
        while not proxy.stop.wait(cfg["status_seconds"]):
            status = proxy.status()
            logs = status["capture"]
            warning = " | CAPTURE INCOMPLETE" if logs["dropped_records"] or logs["disabled_reason"] else ""
            print(f"{timestamp()} | sessions={status['active_sessions']} | "
                  f"logged={logs['written_bytes']/1024**2:.2f} MiB | pending={logs['pending_records']} | "
                  f"connect/forward errors={status['connect_errors']}/{status['forward_errors']} | "
                  f"dropped={logs['dropped_records']} | {logs['disabled_reason'] or 'logging OK'}{warning} | "
                  f"display={status['display'] or 'disabled'} | "
                  f"last error={status['last_error'] or '-'}", flush=True)
    except KeyboardInterrupt:
        print("Stopping local proxy; attached REcom connections will close.")
    finally:
        sessions_closed = proxy.close()
        if display:
            display.close()
        capture.offer(dict(kind="run_stopped", sessions_closed=sessions_closed, capture=capture.status()))
        drained = capture.close()
        print(json.dumps(dict(capture_directory=str(capture.directory), capture=capture.status(),
                              capture_drained=drained, sessions_closed=sessions_closed), indent=2))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SystemExit(f"ERROR: {exc}")
