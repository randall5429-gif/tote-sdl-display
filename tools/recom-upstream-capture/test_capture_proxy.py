"""Local-only tests. No imports of the live application or outbound tote connections."""
import base64
import json
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from capture_proxy import Capture, Proxy, Route, endpoint, prepare_config, read_config, summarize


def wait_for(predicate, timeout=4):
    deadline = time.monotonic()+timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("Timed out waiting for local test condition")


def receive_all(sock):
    chunks = []
    while True:
        raw = sock.recv(32768)
        if not raw:
            return b"".join(chunks)
        chunks.append(raw)


def receive_exact(sock, length):
    chunks = []
    remaining = length
    while remaining:
        chunk = sock.recv(remaining)
        if not chunk:
            raise AssertionError("Unexpected EOF in local test")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


class DummyServer:
    def __init__(self, handler=None):
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(4)
        self.listener.settimeout(0.1)
        self.address = self.listener.getsockname()
        self.stop = threading.Event()
        self.connections = 0
        self.clients = []
        self.workers = []
        self.errors = []
        self.handler = handler or self.echo
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    @staticmethod
    def echo(client):
        while True:
            raw = client.recv(8192)
            if not raw:
                client.shutdown(socket.SHUT_WR)
                return
            client.sendall(raw)

    def serve(self, client):
        try:
            self.handler(client)
        except OSError as exc:
            if not self.stop.is_set():
                self.errors.append(exc)
        finally:
            client.close()

    def run(self):
        while not self.stop.is_set():
            try:
                client, _ = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            self.connections += 1
            client.settimeout(4)
            self.clients.append(client)
            worker = threading.Thread(target=self.serve, args=(client,), daemon=True)
            self.workers.append(worker)
            worker.start()

    def close(self):
        self.stop.set()
        self.listener.close()
        self.thread.join(2)
        for client in self.clients:
            try:
                client.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            client.close()
        for worker in self.workers:
            worker.join(2)


class ProxyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.capture = Capture(self.temp.name)
        self.addCleanup(self.capture.close)
        self.servers = []
        self.proxies = []

    def server(self, handler=None):
        server = DummyServer(handler)
        self.servers.append(server)
        self.addCleanup(server.close)
        return server

    def proxy(self, servers):
        routes = [Route(f"server{index}", ("127.0.0.1", 0), server.address)
                  for index, server in enumerate(servers)]
        proxy = Proxy(routes, self.capture, connect_timeout=1)
        proxy.start()
        self.proxies.append(proxy)
        self.addCleanup(proxy.close)
        return proxy

    def connect(self, proxy, index=0):
        client = socket.create_connection(proxy.bound_routes[index].listen, timeout=4)
        self.addCleanup(client.close)
        return client

    def exchange(self, proxy, payload, index=0):
        with self.connect(proxy, index) as client:
            client.sendall(payload)
            client.shutdown(socket.SHUT_WR)
            self.assertEqual(receive_all(client), payload)
        wait_for(lambda: not proxy.active)

    def finish(self):
        for proxy in self.proxies:
            self.assertTrue(proxy.close())
        self.capture.offer(dict(kind="run_stopped", sessions_closed=True, capture=self.capture.status()))
        self.assertTrue(self.capture.close())

    def records(self):
        return [json.loads(line) for path in sorted(self.capture.directory.glob("*.upstream.jsonl"))
                for line in path.read_bytes().splitlines()]

    def test_no_upstream_dial_until_recom_connects(self):
        server = self.server()
        proxy = self.proxy([server])
        time.sleep(0.15)
        self.assertEqual(server.connections, 0)
        self.exchange(proxy, b"REcom init\0\xff")
        self.assertEqual(server.connections, 1)

    def test_binary_both_routes_and_raw_capture_exact(self):
        servers = [self.server(), self.server()]
        proxy = self.proxy(servers)
        payloads = [bytes(range(256))*1200, b"second\x00\xff\r\n"*6000]
        for index, payload in enumerate(payloads):
            self.exchange(proxy, payload, index)
        self.finish()
        records = self.records()
        for index, payload in enumerate(payloads):
            for direction in ("recom_to_tote", "tote_to_recom"):
                chunks = [r for r in records if r["kind"] == "bytes" and r["route"] == f"server{index}"
                          and r["direction"] == direction]
                offset = 0
                for chunk in chunks:
                    raw = base64.b64decode(chunk["raw_b64"])
                    self.assertEqual(chunk["offset"], offset)
                    self.assertEqual(chunk["byte_count"], len(raw))
                    offset += len(raw)
                self.assertEqual(b"".join(base64.b64decode(r["raw_b64"]) for r in chunks), payload)
        summary = summarize(self.capture.directory)
        self.assertEqual(summary["stream_gaps"], 0)
        self.assertEqual(summary["malformed"], 0)
        self.assertFalse(summary["capture_incomplete"])
        self.assertEqual(summary["tote_to_recom_bytes"], sum(map(len, payloads)))

    def test_unsolicited_server_data_and_half_close(self):
        requests = []
        def handler(client):
            client.sendall(b"hello-from-tote\x00")
            requests.append(receive_all(client))
            client.sendall(b"final-reply\xff")
            client.shutdown(socket.SHUT_WR)
        proxy = self.proxy([self.server(handler)])
        with self.connect(proxy) as client:
            self.assertEqual(receive_exact(client, 16), b"hello-from-tote\x00")
            client.sendall(b"init-request")
            client.shutdown(socket.SHUT_WR)
            self.assertEqual(receive_all(client), b"final-reply\xff")
        wait_for(lambda: not proxy.active)
        self.assertEqual(requests, [b"init-request"])

    def test_server_half_close_keeps_request_direction_open(self):
        requests = []
        def handler(client):
            client.sendall(b"reply")
            client.shutdown(socket.SHUT_WR)
            requests.append(receive_all(client))
        proxy = self.proxy([self.server(handler)])
        with self.connect(proxy) as client:
            self.assertEqual(receive_all(client), b"reply")
            client.sendall(b"still-open")
            client.shutdown(socket.SHUT_WR)
        wait_for(lambda: not proxy.active)
        self.assertEqual(requests, [b"still-open"])

    def test_reconnect_creates_distinct_sessions(self):
        server = self.server()
        proxy = self.proxy([server])
        self.exchange(proxy, b"first")
        self.exchange(proxy, b"second")
        self.finish()
        accepted = [r for r in self.records() if r["kind"] == "accepted"]
        self.assertEqual(len({r["session_id"] for r in accepted}), 2)
        self.assertEqual(server.connections, 2)

    def test_extra_client_rejected_without_extra_upstream(self):
        server = self.server()
        proxy = self.proxy([server])
        first = self.connect(proxy)
        wait_for(lambda: server.connections == 1)
        with self.connect(proxy) as extra:
            try:
                self.assertEqual(extra.recv(1), b"")
            except ConnectionResetError:
                pass
        self.assertEqual(server.connections, 1)
        first.shutdown(socket.SHUT_WR)
        self.assertEqual(receive_all(first), b"")

    def test_unreachable_upstream_closes_client(self):
        unused = socket.socket()
        unused.bind(("127.0.0.1", 0))
        address = unused.getsockname()
        unused.close()
        proxy = Proxy([Route("bad", ("127.0.0.1", 0), address)], self.capture, 1)
        proxy.start()
        self.proxies.append(proxy)
        self.addCleanup(proxy.close)
        with self.connect(proxy) as client:
            try:
                self.assertEqual(client.recv(1), b"")
            except ConnectionResetError:
                pass
        wait_for(lambda: not proxy.active)
        self.finish()
        self.assertTrue(any(r["kind"] == "connect_error" for r in self.records()))

    def test_busy_port_fails_all_or_nothing(self):
        server = self.server()
        occupied = socket.socket()
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        self.addCleanup(occupied.close)
        proxy = Proxy([Route("one", ("127.0.0.1", 0), server.address),
                       Route("two", occupied.getsockname(), server.address)], self.capture)
        with self.assertRaises(OSError):
            proxy.start()
        self.assertEqual(proxy.listeners, [])
        self.assertEqual(proxy.threads, [])
        self.assertEqual(server.connections, 0)

    def test_failed_route_does_not_select_other_host_for_recom(self):
        healthy = self.server()
        unused = socket.socket()
        unused.bind(("127.0.0.1", 0))
        unavailable = unused.getsockname()
        unused.close()
        proxy = Proxy([Route("failed", ("127.0.0.1", 0), unavailable),
                       Route("healthy", ("127.0.0.1", 0), healthy.address)], self.capture, 1)
        proxy.start()
        self.proxies.append(proxy)
        self.addCleanup(proxy.close)
        with self.connect(proxy) as client:
            try:
                self.assertEqual(client.recv(1), b"")
            except ConnectionResetError:
                pass
        wait_for(lambda: not proxy.active)
        self.assertEqual(healthy.connections, 0)
        self.assertEqual(proxy.status()["connect_errors"], 1)
        self.exchange(proxy, b"REcom explicitly chose its second server", 1)
        self.assertEqual(healthy.connections, 1)

    def test_shutdown_unblocks_idle_sessions(self):
        proxy = self.proxy([self.server()])
        client = self.connect(proxy)
        wait_for(lambda: bool(proxy.active))
        self.assertTrue(proxy.close())
        try:
            self.assertEqual(client.recv(1), b"")
        except ConnectionResetError:
            pass
        self.assertFalse(proxy.active)

    def test_disk_error_does_not_break_forwarding(self):
        proxy = self.proxy([self.server()])
        with patch.object(self.capture, "_write_line", side_effect=OSError("test disk full")):
            self.exchange(proxy, b"must still arrive"*100)
            wait_for(lambda: self.capture.status()["disabled_reason"] is not None)
        self.exchange(proxy, b"forwarding despite disabled capture")
        self.assertIn("disk error", self.capture.status()["disabled_reason"])
        self.assertGreater(self.capture.status()["dropped_records"], 0)

    def test_saturated_logger_does_not_block_forwarding(self):
        entered, release = threading.Event(), threading.Event()
        original = self.capture._write_line
        def slow_writer(handle, line):
            entered.set()
            self.assertTrue(release.wait(4))
            original(handle, line)
        self.capture.queue_records = 1
        with patch.object(self.capture, "_write_line", side_effect=slow_writer):
            self.capture.offer(dict(kind="test_block"))
            self.assertTrue(entered.wait(2))
            try:
                proxy = self.proxy([self.server()])
                self.exchange(proxy, b"bounded-queue-must-not-delay-forwarding"*1000)
                self.assertGreater(self.capture.status()["dropped_records"], 0)
                self.assertLessEqual(self.capture.status()["pending_records"], 1)
            finally:
                release.set()
                wait_for(lambda: self.capture.status()["pending_records"] == 0)

    def test_capture_cap_does_not_break_forwarding(self):
        self.capture.limit_bytes = 1024
        self.capture.segment_bytes = 512
        proxy = self.proxy([self.server()])
        self.exchange(proxy, bytes(range(256))*100)
        wait_for(lambda: self.capture.status()["disabled_reason"] is not None)
        self.exchange(proxy, b"another request")
        self.finish()
        self.assertLessEqual(sum(p.stat().st_size for p in self.capture.directory.glob("*")), 1024)
        self.assertTrue(summarize(self.capture.directory)["capture_incomplete"])

    def test_segments_are_bounded_and_original_files_not_overwritten(self):
        self.capture.segment_bytes = 2000
        for index in range(20):
            self.capture.offer(dict(kind="bytes", session_id="s", route="r", direction="tote_to_recom",
                                    offset=index*128), bytes(range(128)))
        self.finish()
        files = list(self.capture.directory.glob("*.upstream.jsonl"))
        self.assertGreater(len(files), 1)
        self.assertTrue(all(p.stat().st_size <= 2000 for p in files))
        self.assertEqual(self.capture.status()["written_records"], 21)

    def test_summary_reports_missing_and_corrupt_data(self):
        self.capture.offer(dict(kind="bytes", session_id="s", route="r", direction="tote_to_recom", offset=9), b"x")
        self.finish()
        file = next(self.capture.directory.glob("*.upstream.jsonl"))
        with file.open("ab") as handle:
            handle.write(b"{bad-json\n")
        summary = summarize(self.capture.directory)
        self.assertEqual(summary["stream_gaps"], 1)
        self.assertEqual(summary["malformed"], 1)
        self.assertTrue(summary["capture_incomplete"])


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.routes = [Route("server01", ("127.0.0.1", 19991), ("198.51.100.13", 9999)),
                       Route("server02", ("127.0.0.1", 19992), ("198.51.100.14", 9999))]
        self.source = self.root/"REcom01.cfg"
        self.original = (b"; original\r\n[PCTIP]\r\nServer01=198.51.100.13\r\n"
                         b"Server02=198.51.100.14\r\nServer03=\r\nServer04=0.0.0.0\r\n"
                         b"CsnNumber=13\r\n[VIDEO]\r\n13,7,1,192.0.2.74:1235:1,192.0.2.74:1236:1\r\n")
        self.source.write_bytes(self.original)

    def test_prepare_changes_only_servers_leaves_original_and_video_intact(self):
        dest = self.root/"candidate.cfg"
        prepare_config(self.source, dest, self.routes)
        self.assertEqual(self.source.read_bytes(), self.original)
        expected = self.original.replace(b"Server01=198.51.100.13", b"Server01=127.0.0.1:19991")
        expected = expected.replace(b"Server02=198.51.100.14", b"Server02=127.0.0.1:19992")
        self.assertEqual(dest.read_bytes(), expected)
        with self.assertRaises(FileExistsError):
            prepare_config(self.source, dest, self.routes)
        self.assertEqual(dest.read_bytes(), expected)

    def test_prepare_refuses_overwrite_of_source(self):
        with self.assertRaises(ValueError):
            prepare_config(self.source, self.source, self.routes)
        self.assertEqual(self.source.read_bytes(), self.original)

    def test_prepare_rejects_ambiguous_or_unexpected_upstream(self):
        for data in (
            self.original.replace(b"198.51.100.13", b"198.51.100.99"),
            self.original.replace(b"Server03=\r", b"Server03=198.51.100.99\r"),
            self.original.replace(b"CsnNumber=13", b"Server01=198.51.100.13"),
            self.original.replace(b"CsnNumber=13", b"ServerPort=3000"),
            self.original.replace(b"Server02=198.51.100.14\r\n", b""),
        ):
            self.source.write_bytes(data)
            with self.assertRaises(ValueError):
                prepare_config(self.source, self.root/"candidate.cfg", self.routes)
            self.assertEqual(self.source.read_bytes(), data)
            self.assertFalse((self.root/"candidate.cfg").exists())

    def test_endpoints_reject_remote_listener_hostname_and_bad_port(self):
        for value in (["192.0.2.74", 19991], ["0.0.0.0", 19991], ["localhost", 19991],
                      ["127.0.0.1", 0], ["127.0.0.1", True], ["127.0.0.1", 65536]):
            with self.assertRaises(ValueError):
                endpoint(value, loopback=True)

    def test_config_validation_does_not_open_network(self):
        path = Path(__file__).with_name("proxy_config.json")
        with patch("socket.socket", side_effect=AssertionError("No sockets in validation")):
            cfg, routes = read_config(path)
        self.assertEqual(routes, self.routes)
        self.assertEqual(cfg["run_limit_mib"], 200)

    def test_duplicate_or_self_routing_config_is_rejected(self):
        default = json.loads(Path(__file__).with_name("proxy_config.json").read_text())
        for field in ("listen", "name", "upstream"):
            cfg = json.loads(json.dumps(default))
            if field == "upstream":
                cfg["routes"][0][field] = cfg["routes"][1]["listen"]
            else:
                cfg["routes"][1][field] = cfg["routes"][0][field]
            path = self.root/"test.json"
            path.write_text(json.dumps(cfg))
            with self.assertRaises(ValueError):
                read_config(path)


if __name__ == "__main__":
    unittest.main()
