"""Manage the local phone receiver and bounded shutdown of its workers."""

import select
import socket
import sys
import threading
import time
from http.server import ThreadingHTTPServer

CLEANUP_TIMEOUT = 20
BIND_FAILURE_MESSAGE = "Port 8765 is in use or has not yet been released, so wait a moment and try again."


def join_worker(worker, deadline):
    if worker is not None and worker.ident is not None:
        worker.join(timeout=max(0, deadline - time.monotonic()))
        if worker.is_alive():
            raise RuntimeError(f"{worker.name} did not stop.")


class _ReceiverSocket(socket.socket):
    """Use short readiness waits so Winsock shutdown can interrupt buffered I/O."""

    def __init__(self, accepted, stopping):
        super().__init__(accepted.family, accepted.type, accepted.proto, fileno=accepted.detach())
        self.stopping = stopping
        self.settimeout(15)

    def settimeout(self, timeout):
        self.io_timeout = timeout
        super().settimeout(0)

    def gettimeout(self):
        return self.io_timeout

    def _io_deadline(self):
        return None if self.io_timeout is None else time.monotonic() + self.io_timeout

    def _wait(self, deadline, *, writing=False):
        while not self.stopping.is_set():
            remaining = 0.05 if deadline is None else max(0, deadline - time.monotonic())
            readers, writers, _ = select.select(
                [] if writing else [self], [self] if writing else [], [], min(remaining, 0.05)
            )
            if readers or writers:
                return
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("Receiver socket timed out.")
        raise ConnectionAbortedError("Receiver is stopping.")

    def recv_into(self, buffer, nbytes=0, flags=0):
        deadline = self._io_deadline()
        while True:
            self._wait(deadline)
            try:
                return super().recv_into(buffer, nbytes, flags)
            except BlockingIOError:
                continue

    def sendall(self, data, flags=0):
        deadline = self._io_deadline()
        pending = memoryview(data)
        while pending:
            self._wait(deadline, writing=True)
            try:
                sent = self.send(pending, flags)
            except BlockingIOError:
                continue
            if not sent:
                raise ConnectionError("Receiver socket stopped sending.")
            pending = pending[sent:]


class PhoneLocationServer(ThreadingHTTPServer):
    allow_reuse_address = sys.platform != "win32"
    allow_reuse_port = False
    block_on_close = False

    def __init__(self, address, handler):
        self.stopping = threading.Event()
        self.lock = threading.Lock()
        self.requests = {}
        super().__init__(address, handler)

    def server_bind(self):
        if sys.platform == "win32":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def serve_forever(self, poll_interval=0.05):
        self.timeout = poll_interval
        while not self.stopping.is_set():
            try:
                self.handle_request()
            except (OSError, ValueError):
                if not self.stopping.is_set():
                    raise

    def get_request(self):
        request, address = super().get_request()
        with request:
            return _ReceiverSocket(request, self.stopping), address

    def handle_error(self, request, client_address):
        if not self.stopping.is_set():
            super().handle_error(request, client_address)

    def process_request(self, request, client_address):
        with self.lock:
            if not self.stopping.is_set():
                worker = threading.Thread(
                    target=self.process_request_thread, args=(request, client_address), daemon=True
                )
                self.requests[request] = worker
                try:
                    worker.start()
                except BaseException:
                    if worker.ident is None:
                        self.requests.pop(request)
                    raise
                return
        self.shutdown_request(request)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self.lock:
                self.requests.pop(request, None)

    def shutdown(self):
        self.stopping.set()

    def stop(self, deadline, receiver):
        self.shutdown()
        with self.lock:
            active = list(self.requests.items())
        errors = []

        def attempt(action):
            try:
                action()
            except (Exception, KeyboardInterrupt) as exc:
                errors.append(exc)

        attempt(self.server_close)
        for request, _ in active:

            def disconnect(request=request):
                try:
                    request.shutdown(socket.SHUT_RDWR)
                except OSError:
                    # The request may have finished while shutdown was starting.
                    pass
                finally:
                    request.close()

            attempt(disconnect)
        attempt(lambda: join_worker(receiver, deadline))
        for _, worker in active:
            attempt(lambda: join_worker(worker, deadline))
        return errors


class ReceiverShutdown:
    """Share one deadline with the tunnel and collect independent shutdown failures."""

    def __init__(self):
        self.event = threading.Event()
        self.deadline = None

    def finish(self, server, receiver, tunnel):
        self.deadline = time.monotonic() + CLEANUP_TIMEOUT
        self.event.set()
        errors = []
        if server is not None:
            try:
                errors.extend(server.stop(self.deadline, receiver))
            except (Exception, KeyboardInterrupt) as exc:
                errors.append(exc)
        try:
            join_worker(tunnel, self.deadline)
        except (Exception, KeyboardInterrupt) as exc:
            errors.append(exc)
        return errors
