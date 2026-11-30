"""Dummy loopback only: test the tee while old-client bytes remain identical."""
import socket
import tempfile
import unittest

from capture_proxy import Capture, Proxy, Route
from display_publisher import DisplayPublisher
from upstream_wire import unpack_frame
from test_capture_proxy import DummyServer, receive_all, wait_for


def raw_frame():
    # One valid transport frame carrying an unsupported drawing layout.
    body = b"A\x0e40350055Selangor\x071BAD"
    size = 10 + len(body)
    return size.to_bytes(2, "little") + b"\x20\x07\x01\x00\x00\rS\x00" + body


class DisplayTeeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.capture = Capture(self.temp.name)
        self.addCleanup(self.capture.close)
        self.server = DummyServer()
        self.addCleanup(self.server.close)

    def proxy(self, display):
        proxy = Proxy([Route("test", ("127.0.0.1", 0), self.server.address)], self.capture, display=display)
        proxy.start()
        self.addCleanup(proxy.close)
        return proxy

    def exchange(self, proxy):
        with socket.create_connection(proxy.bound_routes[0].listen, timeout=3) as client:
            client.sendall(raw_frame())
            client.shutdown(socket.SHUT_WR)
            self.assertEqual(receive_all(client), raw_frame())
        wait_for(lambda: not proxy.active)

    def test_udp_tee_delivers_same_raw_frame_and_preserves_old_client(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            receiver.bind(("127.0.0.1", 0))
            receiver.settimeout(3)
            publisher = DisplayPublisher(receiver.getsockname())
            self.addCleanup(publisher.close)
            self.exchange(self.proxy(publisher))
            packet = receiver.recv(65535)
            self.assertEqual(unpack_frame(packet)[3], raw_frame())

    def test_display_offer_exception_cannot_disconnect_old_client(self):
        class Broken:
            def offer(self, *args):
                raise RuntimeError("Failed display")
            def status(self):
                return {}
        proxy = self.proxy(Broken())
        self.exchange(proxy)
        self.assertGreater(proxy.display_offer_errors, 0)
        self.assertEqual(proxy.forward_errors, 0)

    def test_full_display_queue_cannot_disconnect_old_client(self):
        publisher = DisplayPublisher(("127.0.0.1", 1237), queue_bytes=0)
        self.addCleanup(publisher.close)
        proxy = self.proxy(publisher)
        self.exchange(proxy)
        self.assertGreater(publisher.status()["dropped_chunks"], 0)
        self.assertEqual(proxy.forward_errors, 0)

    def test_no_running_display_does_not_block_old_client(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as socket_for_port:
            socket_for_port.bind(("127.0.0.1", 0))
            destination = socket_for_port.getsockname()
        publisher = DisplayPublisher(destination)
        self.addCleanup(publisher.close)
        self.exchange(self.proxy(publisher))


if __name__ == "__main__":
    unittest.main()
