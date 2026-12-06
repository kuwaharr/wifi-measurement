"""Receive a phone location, read Windows Wi-Fi, run Ookla and print the combined result."""

import argparse
import json
import queue
import re
import secrets
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.cloudflare_tunnel import TunnelCleanupError, run_tunnel
from scripts.phone_location_probe import Handler
from src.phone_location_server import BIND_FAILURE_MESSAGE, PhoneLocationServer, ReceiverShutdown
from src.speedtest import run_speedtest
from src.storage import (
    DEFAULT_DB_PATH,
    FIELDS,
    StorageError,
    initialize_database,
    prepare_measurement,
    save_measurement,
)
from src.wifi import get_wifi_info

LOCATION_TIMEOUT = 180
POLL_INTERVAL = 0.05


class LocationInbox:
    """Atomically accept one location before the deadline; notify after its HTTP response."""

    def __init__(self):
        self.lock = threading.Lock()
        self.responded = threading.Event()
        self.location = None
        self.deadline = None
        self.accepting = True

    def on_ready(self):
        with self.lock:
            if self.deadline is None:
                self.deadline = time.monotonic() + LOCATION_TIMEOUT

    def accept(self, data):
        with self.lock:
            if not self.accepting or self.location is not None:
                return False
            if self.deadline is not None and time.monotonic() >= self.deadline:
                self.accepting = False
                return False
            self.location = data.copy()
            return True

    def check(self):
        with self.lock:
            if self.location is not None:
                return self.location
            if self.deadline is not None and time.monotonic() >= self.deadline:
                self.accepting = False
                raise RuntimeError("Timed out waiting for phone location (180 seconds after QR display).")
            return None

    def close(self):
        with self.lock:
            self.accepting = False

    def tunnel_ended(self):
        with self.lock:
            if self.location is None:
                self.accepting = False


def main(argv=()):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args(argv)
    try:
        initialize_database(DEFAULT_DB_PATH)
    except KeyboardInterrupt as exc:
        print(str(exc) or "Database preparation interrupted.", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"Database preparation failed ({DEFAULT_DB_PATH}): {exc}", file=sys.stderr)
        return 1
    inbox = LocationInbox()
    shutdown = ReceiverShutdown()
    stop = shutdown.event
    tunnel_results = queue.Queue()
    server_errors = queue.Queue()
    server = None
    receiver = None
    tunnel = None
    exit_code = 1
    stage = "Location reception"
    persistence = None
    row_id = None
    cleanup_errors = []
    token = None

    def error_detail(error):
        detail = str(error)
        if token:
            detail = detail.replace(token, "[redacted token]")
        return re.sub(r"https://[^\s]*\.trycloudflare\.com[^\s]*", "[redacted public URL]", detail)

    def tunnel_worker():
        try:
            code = run_tunnel(
                token, stop_event=stop, on_ready=inbox.on_ready, cleanup_deadline=lambda: shutdown.deadline
            )
            error = None
        except BaseException as exc:
            code, error = 1, exc
        inbox.tunnel_ended()
        tunnel_results.put((code, error, stop.is_set()))

    def serve():
        try:
            server.serve_forever(poll_interval=POLL_INTERVAL)
        except BaseException as exc:
            server_errors.put(exc)

    def check_workers():
        try:
            server_error = server_errors.get_nowait()
        except queue.Empty:
            pass
        else:
            if inbox.check() is None:
                raise RuntimeError(f"Location server failed: {error_detail(server_error)}")
            print("Warning: location server stopped after location was accepted.", file=sys.stderr)
        try:
            code, error, requested = tunnel_results.get_nowait()
        except queue.Empty:
            return
        if requested and code == 0 and error is None:
            return
        detail = error_detail(error) if error is not None else f"exit code {code}"
        if isinstance(error, TunnelCleanupError):
            cleanup_errors.append(error)
        if inbox.check() is None:
            raise RuntimeError(f"Tunnel stopped before location was accepted: {detail}")
        print(f"Warning: tunnel stopped after location was accepted ({detail}); continuing.", file=sys.stderr)

    try:
        token = secrets.token_urlsafe(24)
        try:
            server = PhoneLocationServer(("127.0.0.1", 8765), Handler)
        except OSError:
            print(BIND_FAILURE_MESSAGE, file=sys.stderr)
            return 1
        server.token = token
        server.on_location = inbox.accept
        server.on_location_responded = inbox.responded.set
        receiver = threading.Thread(target=serve, name="measurement-http", daemon=True)
        receiver.start()
        print("Waiting for phone location. Stay in the same place until Speedtest finishes.", flush=True)
        tunnel = threading.Thread(target=tunnel_worker, name="measurement-tunnel", daemon=True)
        tunnel.start()
        while True:
            check_workers()
            location = inbox.check()
            if location is not None and inbox.responded.is_set():
                break
            inbox.responded.wait(POLL_INTERVAL)
        print("Location accepted. Acquiring Wi-Fi information...", flush=True)
        stage = "Wi-Fi acquisition"
        wifi = get_wifi_info()
        print("Wi-Fi acquired. Starting one Speedtest...", flush=True)
        stage = "Speedtest"
        speedtest = run_speedtest()
        check_workers()
        stage = "Measurement validation"
        measurement = {"location": location, "wifi": wifi, "speedtest": speedtest}
        record = prepare_measurement(measurement)
        stage = "Measurement JSON serialization"
        missing = []
        for column, path, *_ in FIELDS:
            if record[column] is None:
                missing.append(path)
                parent = measurement
                parts = path.split(".")
                for key in parts[:-1]:
                    if parent.get(key) is None:
                        parent[key] = {}
                    parent = parent[key]
                parent[parts[-1]] = None
        result_json = json.dumps({**measurement, "attempt_count": 1}, indent=2, allow_nan=False)
        stage = "Database save"
        try:
            row_id = save_measurement(record, DEFAULT_DB_PATH)
        except KeyboardInterrupt as exc:
            persistence = getattr(exc, "outcome", "not saved")
            row_id = getattr(exc, "row_id", None)
            raise
        except Exception as exc:
            persistence = exc.outcome if isinstance(exc, StorageError) else "not saved"
            row_id = exc.row_id if isinstance(exc, StorageError) else None
            outcome_message = "DB persistence outcome unknown" if persistence == "unknown" else f"DB {persistence}"
            print(
                f"Database save failed ({DEFAULT_DB_PATH}): {outcome_message}. "
                f"Check database before retrying. {error_detail(exc)}",
                file=sys.stderr,
            )
        else:
            persistence = "saved"
            exit_code = 0
        stage = "Display"
        if persistence == "saved":
            print(f"Database saved: {DEFAULT_DB_PATH.resolve()} (row ID {row_id}).", file=sys.stderr)
            if missing:
                print("Missing measurement fields: " + ", ".join(missing), file=sys.stderr)
        print(result_json, flush=True)
    except KeyboardInterrupt:
        detail = f" DB {persistence}." if persistence else ""
        if row_id is not None:
            detail += f" Row ID {row_id}."
        if persistence == "unknown":
            detail += " Check database before retrying."
        print(f"{stage} interrupted.{detail}", file=sys.stderr)
        exit_code = 130
    except Exception as exc:
        detail = f" Data saved (row ID {row_id})." if persistence == "saved" else ""
        print(f"{stage} failed: {error_detail(exc)}.{detail}", file=sys.stderr)
        exit_code = 1
    finally:
        inbox.close()
        cleanup_errors.extend(shutdown.finish(server, receiver, tunnel))
        try:
            check_workers()
        except (Exception, KeyboardInterrupt) as exc:
            if stage != "Location reception" or exit_code == 0:
                cleanup_errors.append(exc)
        for error in cleanup_errors:
            if isinstance(error, KeyboardInterrupt):
                exit_code = 130
                print("Cleanup interrupted.", file=sys.stderr)
            else:
                if exit_code != 130:
                    exit_code = 1
                prefix = "Data saved; cleanup failed" if persistence == "saved" else "Cleanup failed"
                print(f"{prefix}: {error_detail(error)}", file=sys.stderr)
    return exit_code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
