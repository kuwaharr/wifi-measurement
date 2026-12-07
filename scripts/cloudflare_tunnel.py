"""Launch a temporary Cloudflare tunnel for the phone location probe."""

import argparse
import ipaddress
import queue
import re
import subprocess
import sys
import threading
import time
from collections import deque
from urllib.parse import urlencode, urlsplit

PUBLIC_URL_PATTERN = re.compile(r"https://[^\s|<>\x22\x27]+", re.IGNORECASE)
QUICK_TUNNEL_HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.trycloudflare\.com", re.IGNORECASE)
LOG_WARNING = re.compile(r"^\s*(?:\S+\s+)?(?:ERR|WRN|ERROR|WARN|WARNING)\b", re.IGNORECASE)
DIAGNOSTIC_PUBLIC_URL = re.compile(
    r"https://(?:[^\s/?#]+@)?(?:[a-z0-9-]+\.)*trycloudflare\.com"
    r"(?![\w-]|\.[\w-])(?:[/:?#][^\s|<>\x22\x27]*)?",
    re.IGNORECASE,
)
IPV4_CANDIDATE = r"(?:[0-9]{1,3}\.){3}[0-9]{1,3}"
IPV4_IN_CANDIDATE = re.compile(rf"(?<![\w.]){IPV4_CANDIDATE}(?!\w|\.[0-9])")
IP_CANDIDATE = re.compile(
    rf"(?<![\w.])(?:(?=[a-f0-9.]*:[a-f0-9.]*:)[a-f0-9:.]*[a-f0-9:]"
    rf"(?:%[\w.~\-]+)?|{IPV4_CANDIDATE})(?!\w|\.[0-9])",
    re.IGNORECASE,
)


class TunnelCleanupError(RuntimeError):
    """The tunnel resources could not be fully released."""


def redact_diagnostic(value, token=None):
    """Render a single diagnostic line with sensitive connection details removed."""

    def redact_address(candidate):
        try:
            address = ipaddress.ip_address(candidate)
        except ValueError:
            return None
        return candidate if address.is_loopback else "[redacted IP]"

    def redact_ip(match):
        candidate = match.group()
        redacted = redact_address(candidate)
        if redacted is not None:
            return redacted
        endpoint = candidate.removesuffix(":")
        punctuation = candidate[len(endpoint):]
        if punctuation:
            redacted = redact_address(endpoint)
            if redacted is not None:
                return redacted + punctuation
        host, separator, port = endpoint.rpartition(":")
        if separator and port.isdecimal():
            redacted = redact_address(host)
            if redacted is not None:
                return f"{redacted}:{port}{punctuation}"
        # An IPv4 endpoint followed by punctuation can resemble an IPv6 candidate.
        return IPV4_IN_CANDIDATE.sub(lambda part: redact_address(part.group()) or part.group(), candidate)

    detail = DIAGNOSTIC_PUBLIC_URL.sub("[redacted public URL]", str(value))
    if token:
        detail = detail.replace(token, "[redacted token]")
    return " ".join(IP_CANDIDATE.sub(redact_ip, detail).splitlines())


def _public_origin(candidate):
    if any(character.isspace() or ord(character) < 32 for character in candidate):
        raise ValueError("Expected a Cloudflare Quick Tunnel HTTPS URL.")
    parsed = urlsplit(candidate)
    if (
        parsed.scheme != "https"
        or not QUICK_TUNNEL_HOST.fullmatch(parsed.netloc)
        or parsed.netloc.lower() in {"api.trycloudflare.com", "www.trycloudflare.com"}
        or parsed.path not in {"", "/"}
        or "?" in candidate
        or "#" in candidate
    ):
        raise ValueError("Expected a Cloudflare Quick Tunnel HTTPS URL.")
    return f"https://{parsed.netloc}"


def extract_public_url(line):
    if LOG_WARNING.search(line):
        return None
    for match in PUBLIC_URL_PATTERN.finditer(line):
        try:
            return _public_origin(match.group())
        except ValueError:
            continue
    return None


def build_web_location_url(public_url, token):
    origin = _public_origin(public_url)
    if not token:
        raise ValueError("A receiver token is required.")
    return f"{origin}/phone-location?{urlencode({'token': token})}"


def print_qr_code(url):
    import qrcode

    qr = qrcode.QRCode(border=4)
    qr.add_data(url)
    qr.make(fit=True)
    # Force text output; avoid terminal-specific ANSI color handling on Windows.
    qr.print_ascii(tty=False, invert=True)


def _read_output(stream, messages):
    try:
        for line in stream:
            messages.put(line.rstrip())
    finally:
        messages.put(None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--token", required=True, help="Session token of an already running receiver")
    args = parser.parse_args()
    if not args.token or not args.token.isascii() or not re.fullmatch(r"[A-Za-z0-9_-]+", args.token):
        parser.error("Use the URL-safe session token printed by the receiver.")
    return run_tunnel(args.token)


def run_tunnel(token, *, stop_event=None, on_ready=None, cleanup_deadline=None):
    """Display the destination QR and monitor cloudflared until interrupted or failed."""
    if stop_event is not None and stop_event.is_set():
        return 0
    try:
        import qrcode  # noqa: F401
    except ImportError:
        print("Missing qrcode. Run: .\\.venv\\Scripts\\python.exe -m pip install qrcode==8.2", file=sys.stderr)
        return 1
    print("Starting Cloudflare Tunnel to http://127.0.0.1:8765 ...", flush=True)
    print("Press Ctrl+C to stop.", flush=True)
    try:
        process = subprocess.Popen(
            ["cloudflared", "tunnel", "--url", "http://127.0.0.1:8765", "--no-autoupdate"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
    except OSError as exc:
        detail = redact_diagnostic(exc, token)
        print(f"Could not start cloudflared. Check that it is installed and on PATH: {detail}", file=sys.stderr)
        return 1

    messages = queue.Queue()
    reader = threading.Thread(target=_read_output, args=(process.stdout, messages), daemon=True)
    recent_logs = deque(maxlen=20)
    public_url = None
    deadline = time.monotonic() + 60
    try:
        reader.start()
        while True:
            if stop_event is not None and stop_event.is_set():
                return 0
            if public_url is None and time.monotonic() >= deadline:
                raise RuntimeError("Cloudflare did not generate a public URL within 60 seconds.")
            try:
                line = messages.get(timeout=0.2)
            except queue.Empty:
                continue
            if line is None:
                code = process.poll()
                detail = f"exit code {code}" if code is not None else "output stream closed"
                raise RuntimeError(f"cloudflared stopped unexpectedly ({detail}).")
            recent_logs.append(line)
            found_url = extract_public_url(line)
            if found_url and public_url is None:
                public_url = found_url
                location_url = build_web_location_url(public_url, token)
                print("\n" + "=" * 72, flush=True)
                print("PHONE WEB PAGE URL", flush=True)
                print(f"\n{location_url}\n", flush=True)
                print_qr_code(location_url)
                print("=" * 72, flush=True)
                print(
                    "Scan with your phone camera and open in your browser. Connection may take a moment.",
                    flush=True,
                )
                print("This temporary URL can change each time you restart the tunnel.", flush=True)
                if on_ready is not None:
                    on_ready()
            elif public_url and LOG_WARNING.search(line):
                print(f"cloudflared: {redact_diagnostic(line, token)}", file=sys.stderr, flush=True)
    except KeyboardInterrupt:
        print("\nStopping the tunnel...", flush=True)
        return 0
    except (RuntimeError, subprocess.TimeoutExpired, UnicodeError) as exc:
        print(redact_diagnostic(exc, token), file=sys.stderr)
        if recent_logs:
            print("Recent cloudflared output:", file=sys.stderr)
            for line in recent_logs:
                print(redact_diagnostic(line, token), file=sys.stderr)
        return 1
    finally:
        deadline = cleanup_deadline() if cleanup_deadline is not None else None
        if deadline is None:
            deadline = time.monotonic() + 20
        _stop_process(process, reader, deadline)


def _stop_process(process, reader, deadline):
    def remaining(limit):
        return min(limit, max(0, deadline - time.monotonic()))

    failure = None
    try:
        if process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=remaining(5))
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=remaining(5))
    except Exception as exc:
        failure = exc
    try:
        if reader.ident is not None:
            reader.join(timeout=remaining(2))
        if reader.is_alive():
            raise RuntimeError("Cloudflare output reader did not stop.")
        # Closing a stream still held by its reader can itself block.
        process.stdout.close()
    except Exception as exc:
        failure = failure or exc
    if failure is not None:
        raise TunnelCleanupError("Could not stop the cloudflared process or its output reader.") from failure


if __name__ == "__main__":
    sys.exit(main())
