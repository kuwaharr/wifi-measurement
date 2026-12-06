"""Receive iPhone location JSON through an automatically managed tunnel until Ctrl+C."""

import argparse
import json
import math
import queue
import secrets
import sys
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

if __package__:
    from .cloudflare_tunnel import redact_diagnostic, run_tunnel
else:
    from cloudflare_tunnel import redact_diagnostic, run_tunnel

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.phone_location_server import BIND_FAILURE_MESSAGE, PhoneLocationServer, ReceiverShutdown

PAGE_PATH = Path(__file__).resolve().parents[1] / "web" / "phone-location.html"


def valid_token(query, expected):
    tokens = parse_qs(query, keep_blank_values=True).get("token", [])
    return len(tokens) == 1 and secrets.compare_digest(tokens[0].encode("utf-8"), expected.encode("utf-8"))


class LocationError(ValueError):
    def __init__(self, message, field=None, stage="validation"):
        super().__init__(message)
        self.field = field
        self.stage = stage


def validate_location(data):
    """Select valid location fields without trusting client-provided receive times."""
    if not isinstance(data, dict):
        raise LocationError("Location must be a JSON object.")
    for field in ("latitude", "longitude", "sent_at"):
        if field not in data:
            raise LocationError(f"Missing required field: {field}.", field)
    result = {}
    for field, minimum, maximum in (
        ("latitude", -90, 90),
        ("longitude", -180, 180),
    ):
        value = data[field]
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            raise LocationError(f"{field} must be a numeric string or a JSON number.", field, "conversion")
        try:
            value = float(value.strip() if isinstance(value, str) else value)
        except (ValueError, TypeError, OverflowError) as exc:
            raise LocationError(f"{field} could not be converted to float.", field, "conversion") from exc
        if not math.isfinite(value):
            raise LocationError(f"{field} must be finite.", field)
        if not minimum <= value <= maximum:
            raise LocationError(f"{field} must be between {minimum} and {maximum}.", field)
        result[field] = value
    value = data["sent_at"]
    if not isinstance(value, str):
        raise LocationError("sent_at must be a JSON string containing an ISO 8601 datetime with a timezone.", "sent_at")
    try:
        if "T" not in value:
            raise ValueError
        sent_at = datetime.fromisoformat(value)
    except ValueError as exc:
        raise LocationError(
            "sent_at has an invalid ISO 8601 datetime format. Example: 2026-11-04T12:00:00Z.", "sent_at"
        ) from exc
    if sent_at.utcoffset() is None:
        raise LocationError("sent_at is missing a timezone. Use Z or an offset such as -05:00.", "sent_at")
    try:
        result["sent_at"] = sent_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    except (ValueError, OverflowError) as exc:
        raise LocationError("sent_at is outside the supported datetime range after UTC conversion.", "sent_at") from exc
    for field in ("location_type", "location_name", "location_detail"):
        if field not in data:
            raise LocationError(f"Missing required field: {field}.", field)
        value = data[field]
        if not isinstance(value, str):
            raise LocationError(f"{field} must be a JSON string.", field)
        if field == "location_type":
            if value not in ("inside", "outside"):
                raise LocationError("location_type must be inside or outside.", field)
        else:
            value = value.strip()
            maximum = 200 if field == "location_name" else 500
            if not 1 <= len(value) <= maximum:
                raise LocationError(f"{field} must contain 1 to {maximum} characters after trimming.", field)
            if "\x00" in value:
                raise LocationError(f"{field} must not contain NUL characters.", field)
        result[field] = value
    return result


def reject_constant(value):
    raise ValueError("Non-finite JSON numbers are not allowed.")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        # Never log request lines: they may contain the session token.
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def send_json(self, status, data):
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlsplit(self.path)
        resources = {
            "/phone-location": (PAGE_PATH, "text/html; charset=utf-8"),
            "/phone-location.css": (PAGE_PATH.with_suffix(".css"), "text/css; charset=utf-8"),
            "/phone-location.js": (PAGE_PATH.with_suffix(".js"), "text/javascript; charset=utf-8"),
        }
        if url.path in resources:
            if url.path == "/phone-location" and not valid_token(url.query, self.server.token):
                self.send_json(403, {"error": "Missing or invalid token."})
                return
            path, content_type = resources[url.path]
            try:
                body = path.read_bytes()
            except OSError:
                print("Could not read phone location page.", file=sys.stderr)
                self.send_json(500, {"error": "Location page is unavailable."})
                return
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)
            return
        if urlsplit(self.path).path != "/location":
            self.send_json(404, {"error": "Use /location."})
            return
        self.send_json(200, {"status": "ready", "message": "POST location JSON to this URL."})

    def do_POST(self):
        url = urlsplit(self.path)
        if url.path != "/location":
            self.send_json(404, {"error": "Use POST /location."})
            return

        if not valid_token(url.query, self.server.token):
            self.send_json(403, {"error": "Missing or invalid token."})
            return
        if self.headers.get_content_type() != "application/json":
            self.send_json(415, {"error": "Content-Type must be application/json."})
            return

        if self.headers.get("Transfer-Encoding") is not None:
            self.send_json(400, {"error": "Send JSON with Content-Length instead of Transfer-Encoding."})
            return
        if self.headers.get("Content-Length") is None:
            self.send_json(411, {"error": "Content-Length is required."})
            return
        try:
            length = int(self.headers["Content-Length"])
            if length < 0:
                raise ValueError
        except ValueError:
            self.send_json(400, {"error": "Invalid Content-Length."})
            return
        if length > 65536:
            self.send_json(413, {"error": "JSON payload must not exceed 64 KiB."})
            return

        try:
            body = self.rfile.read(length)
        except TimeoutError:
            self.send_json(408, {"error": "Timed out reading the request body."})
            return
        if len(body) != length:
            self.send_json(400, {"error": "Incomplete request body."})
            return
        try:
            data = json.loads(body, parse_constant=reject_constant)
        except UnicodeError:
            self.send_json(400, {"stage": "json_decode", "error": "Request body has an invalid JSON text encoding."})
            return
        except json.JSONDecodeError as exc:
            self.send_json(
                400,
                {
                    "stage": "json_decode",
                    "error": f"Invalid JSON syntax at line {exc.lineno}, column {exc.colno}: {exc.msg}.",
                },
            )
            return
        except RecursionError:
            self.send_json(400, {"stage": "json_decode", "error": "JSON nesting is too deep."})
            return
        except ValueError:
            self.send_json(
                400,
                {
                    "stage": "json_decode",
                    "error": "Invalid JSON number. NaN, Infinity and excessively long integers are not accepted.",
                },
            )
            return
        try:
            data = validate_location(data)
        except LocationError as exc:
            response = {"stage": exc.stage, "error": str(exc)}
            if exc.field is not None:
                response["field"] = exc.field
            self.send_json(400, response)
            return

        data["received_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        on_location = getattr(self.server, "on_location", None)
        if on_location is not None:
            if not on_location(data):
                self.send_json(409, {"error": "Location is no longer being accepted."})
                return
            try:
                self.send_json(200, {"status": "ok"})
            except OSError:
                print("Could not send location acknowledgement; accepted location retained.", file=sys.stderr)
            finally:
                on_responded = getattr(self.server, "on_location_responded", None)
                if on_responded is not None:
                    on_responded()
            return
        print(json.dumps(data, indent=2, allow_nan=False), flush=True)
        self.send_json(200, {"status": "ok"})


def main(argv=()):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args(argv)
    token = secrets.token_urlsafe(24)
    try:
        server = PhoneLocationServer(("127.0.0.1", 8765), Handler)
    except OSError:
        print(BIND_FAILURE_MESSAGE, file=sys.stderr)
        return 1
    shutdown = ReceiverShutdown()
    results = queue.Queue()
    done = threading.Event()
    receiver = tunnel = None
    exit_code = 0

    def run_worker(label, action):
        try:
            results.put((label, action(), None))
        except (Exception, KeyboardInterrupt) as exc:
            results.put((label, 1, exc))
        finally:
            done.set()

    try:
        server.token = token
        print("Local server: http://127.0.0.1:8765/location (accessible on this laptop only).", flush=True)
        print("Starting the tunnel automatically.", flush=True)
        print(
            "Required JSON: latitude, longitude, sent_at, location_type, location_name and location_detail.", flush=True
        )
        print("Ctrl+C stops both receiver and tunnel. Received data is printed without being saved.", flush=True)
        receiver = threading.Thread(
            target=run_worker, args=("Receiver", server.serve_forever), name="location-http", daemon=True
        )
        tunnel = threading.Thread(
            target=run_worker,
            args=(
                "Tunnel",
                lambda: run_tunnel(token, stop_event=shutdown.event, cleanup_deadline=lambda: shutdown.deadline),
            ),
            name="location-tunnel",
            daemon=True,
        )
        receiver.start()
        tunnel.start()
        while not done.wait(0.1):
            pass
    except KeyboardInterrupt:
        print("Stopping receiver and tunnel.", file=sys.stderr)
    except Exception:
        print("Could not start receiver or tunnel worker.", file=sys.stderr)
        exit_code = 1
    finally:
        for error in shutdown.finish(server, receiver, tunnel):
            detail = redact_diagnostic(error, token) or "No details were provided."
            print(f"Cleanup failed: {detail}", file=sys.stderr)
            exit_code = 1
        while not results.empty():
            label, code, error = results.get_nowait()
            if error is not None:
                detail = redact_diagnostic(error, token) or "No details were provided."
                print(f"{label} failed: {detail}", file=sys.stderr)
            elif code:
                print(f"{label} failed: exit code {code}.", file=sys.stderr)
            if code:
                exit_code = 1
        print("\nStopped listening." if exit_code == 0 else "\nReceiver ended with errors.", flush=True)
    return exit_code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
