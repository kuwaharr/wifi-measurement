import socket
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler
from unittest.mock import Mock, patch

from src.phone_location_server import PhoneLocationServer, ReceiverShutdown


class PhoneLocationServerTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows exclusive bind")
    def test_windows_exclusive_bind_and_restart_after_graceful_connection(self):
        with PhoneLocationServer(("127.0.0.1", 0), BaseHTTPRequestHandler) as server:
            address = server.server_address
            with self.assertRaises(OSError):
                PhoneLocationServer(address, BaseHTTPRequestHandler)
            with socket.create_connection(address, timeout=1) as client:
                accepted, _ = server.get_request()
                with accepted:
                    accepted.settimeout(1)
                    client.shutdown(socket.SHUT_WR)
                    self.assertEqual(accepted.recv_into(bytearray(1)), 0)
                    accepted.shutdown(socket.SHUT_WR)
                    self.assertEqual(client.recv(1), b"")
        with PhoneLocationServer(address, BaseHTTPRequestHandler):
            pass

    def test_exclusive_option_is_set_before_bind(self):
        server = PhoneLocationServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
        try:
            calls = []
            fake_socket = Mock()
            fake_socket.setsockopt.side_effect = lambda *args: calls.append(args)
            with (
                patch("src.phone_location_server.sys.platform", "win32"),
                patch.object(socket, "SO_EXCLUSIVEADDRUSE", 999, create=True),
                patch.object(server, "socket", fake_socket),
                patch(
                    "src.phone_location_server.ThreadingHTTPServer.server_bind",
                    side_effect=lambda: calls.append("bind"),
                ),
            ):
                server.server_bind()
            self.assertEqual(
                calls,
                [
                    (socket.SOL_SOCKET, socket.SO_REUSEADDR, 0),
                    (socket.SOL_SOCKET, 999, 1),
                    "bind",
                ],
            )
        finally:
            server.server_close()

    def test_shutdown_unblocks_partial_headers_and_body(self):
        for payload in (
            b"POST / HTTP/1.0\r\nContent-L",
            b"POST / HTTP/1.0\r\nContent-Length: 5\r\n\r\nx",
        ):
            with self.subTest(payload=payload):
                started = threading.Event()

                class Handler(BaseHTTPRequestHandler):
                    def setup(self):
                        super().setup()
                        self.connection.settimeout(15)

                    def handle(self):
                        started.set()
                        super().handle()

                    def do_POST(self):
                        self.rfile.read(5)

                with PhoneLocationServer(("127.0.0.1", 0), Handler) as server:
                    worker = threading.Thread(target=server.serve_forever, daemon=True)
                    worker.start()
                    try:
                        with socket.create_connection(server.server_address, timeout=1) as client:
                            for byte in payload:
                                client.sendall(bytes([byte]))
                            self.assertTrue(started.wait(1))
                            self.assertEqual(server.stop(time.monotonic() + 2, worker), [])
                    finally:
                        server.stop(time.monotonic() + 2, worker)
                    self.assertFalse(worker.is_alive())
                    self.assertFalse(server.requests)

    def test_stopped_receiver_rejects_new_work(self):
        with PhoneLocationServer(("127.0.0.1", 0), BaseHTTPRequestHandler) as server:
            server.shutdown()
            request = Mock()
            server.process_request(request, None)
            self.assertFalse(server.requests)
            request.close.assert_called_once()
            self.assertEqual(server.stop(time.monotonic(), None), [])

    def test_other_worker_is_stopped_even_when_receiver_shutdown_fails(self):
        shutdown = ReceiverShutdown()
        server, receiver, tunnel = Mock(), Mock(), Mock()
        tunnel.is_alive.return_value = False
        server.stop.side_effect = OSError("close failed")
        with patch("src.phone_location_server.time.monotonic", side_effect=[100, 117]):
            errors = shutdown.finish(server, receiver, tunnel)
        self.assertTrue(shutdown.event.is_set())
        server.stop.assert_called_once_with(120, receiver)
        tunnel.join.assert_called_once_with(timeout=3)
        self.assertIsInstance(errors[0], OSError)
