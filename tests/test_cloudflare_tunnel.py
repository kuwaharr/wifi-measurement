import io
import subprocess
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from scripts.cloudflare_tunnel import (
    TunnelCleanupError,
    _stop_process,
    build_web_location_url,
    extract_public_url,
    main,
    print_qr_code,
    redact_diagnostic,
    run_tunnel,
)


class TunnelTests(unittest.TestCase):
    def test_redaction_recovers_addresses_next_to_ports_and_delimiters(self):
        for message, expected in (
            ("dial tcp 198.41.192.7:7844: i/o timeout", "dial tcp [redacted IP]:7844: i/o timeout"),
            ("connection to 2001:db8::1: refused", "connection to [redacted IP]: refused"),
            ("addr:198.51.100.1 ip=198.51.100.2", "addr:[redacted IP] ip=[redacted IP]"),
            ("addr:[2606:4700:a0::7]:7844:", "addr:[[redacted IP]]:7844:"),
            ("addr:2001:db8::", "addr:[redacted IP]"),
            ("connection to ::ffff:192.0.2.1:7844: refused", "connection to [redacted IP]:7844: refused"),
            ("addr:127.0.0.1:8765: [::1]:8765 ::1:", "addr:127.0.0.1:8765: [::1]:8765 ::1:"),
        ):
            with self.subTest(message=message):
                self.assertEqual(redact_diagnostic(message), expected)

    def test_redaction_leaves_non_addresses_unchanged(self):
        message = "12:00:00 2024-01-01T12:00:00Z aa:bb:cc:dd:ee:ff 2024.12.0 invalid::value 999.1.2.3:42:"
        self.assertEqual(redact_diagnostic(message), message)

    def test_redaction_preserves_loopback_ports_timestamps_and_other_details(self):
        detail = (
            "12:00:00 token=session-secret https://Example.TRYCLOUDFLARE.COM/phone?token=session-secret "
            "198.51.100.1:7844 [2001:db8::1]:7844 ::ffff:192.0.2.1 fe80::1%eth0 "
            "127.0.0.1:8765 [::1]:8765 999.1.2.3"
        )
        self.assertEqual(
            redact_diagnostic(detail, "session-secret"),
            "12:00:00 token=[redacted token] [redacted public URL] "
            "[redacted IP]:7844 [[redacted IP]]:7844 [redacted IP] [redacted IP] "
            "127.0.0.1:8765 [::1]:8765 999.1.2.3",
        )

    def test_warning_after_ready_prints_redacted_details_and_early_warning_is_quiet(self):
        process = Mock(stdout=io.StringIO())
        process.poll.return_value = None
        with (
            patch("scripts.cloudflare_tunnel.subprocess.Popen", return_value=process),
            patch("scripts.cloudflare_tunnel.queue.Queue") as queue_type,
            patch("scripts.cloudflare_tunnel.print_qr_code"),
            redirect_stderr(io.StringIO()) as errors,
            redirect_stdout(io.StringIO()) as output,
        ):
            queue_type.return_value.get.side_effect = [
                "ERR early warning",
                "INF | https://quiet-otter.trycloudflare.com |",
                "WRN retry https://quiet-otter.trycloudflare.com session-secret 198.51.100.1:7844: timeout",
                KeyboardInterrupt,
            ]
            self.assertEqual(run_tunnel("session-secret"), 0)
        self.assertEqual(
            errors.getvalue(),
            "cloudflared: WRN retry [redacted public URL] [redacted token] [redacted IP]:7844: timeout\n",
        )
        self.assertIn("https://quiet-otter.trycloudflare.com/phone-location?token=session-secret", output.getvalue())

    def test_stop_before_start_does_not_spawn(self):
        stop = threading.Event()
        stop.set()
        ready = Mock()
        with patch("scripts.cloudflare_tunnel.subprocess.Popen") as popen:
            self.assertEqual(run_tunnel("test", stop_event=stop, on_ready=ready), 0)
        popen.assert_not_called()
        ready.assert_not_called()

    def test_stop_after_qr_calls_ready_once_and_cleans_up(self):
        stop = threading.Event()
        process = Mock()
        process.stdout = io.StringIO()
        process.poll.return_value = None
        order = []

        def ready():
            order.append("ready")
            stop.set()

        with (
            patch("scripts.cloudflare_tunnel.subprocess.Popen", return_value=process),
            patch("scripts.cloudflare_tunnel.queue.Queue") as queue_type,
            patch("scripts.cloudflare_tunnel.print_qr_code", side_effect=lambda url: order.append("qr")),
            redirect_stdout(io.StringIO()),
        ):
            queue_type.return_value.get.side_effect = [
                "ERR https://invalid.trycloudflare.com",
                "INF | https://quiet-otter.trycloudflare.com |",
            ]
            self.assertEqual(run_tunnel("test", stop_event=stop, on_ready=ready), 0)
        self.assertEqual(order, ["qr", "ready"])
        process.terminate.assert_called_once()
        self.assertTrue(process.stdout.closed)

    def test_stop_during_url_wait_cleans_up_without_ready(self):
        stop = threading.Event()
        ready = Mock()
        process = Mock()
        process.stdout = io.StringIO()
        process.poll.return_value = None

        def line(**kwargs):
            stop.set()
            return "INF still connecting"

        with (
            patch("scripts.cloudflare_tunnel.subprocess.Popen", return_value=process),
            patch("scripts.cloudflare_tunnel.queue.Queue") as queue_type,
            redirect_stdout(io.StringIO()),
        ):
            queue_type.return_value.get.side_effect = line
            self.assertEqual(run_tunnel("test", stop_event=stop, on_ready=ready), 0)
        ready.assert_not_called()
        process.terminate.assert_called_once()
        self.assertTrue(process.stdout.closed)

    def test_ready_exception_is_reported_and_cleaned_up(self):
        process = Mock()
        process.stdout = io.StringIO()
        process.poll.return_value = None
        with (
            patch("scripts.cloudflare_tunnel.subprocess.Popen", return_value=process),
            patch("scripts.cloudflare_tunnel.queue.Queue") as queue_type,
            patch("scripts.cloudflare_tunnel.print_qr_code"),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            queue_type.return_value.get.return_value = "INF | https://quiet-otter.trycloudflare.com |"
            self.assertEqual(run_tunnel("test", on_ready=Mock(side_effect=RuntimeError("ready failed"))), 1)
        process.terminate.assert_called_once()
        self.assertTrue(process.stdout.closed)

    def test_cli_forwards_token_to_callable(self):
        with (
            patch("sys.argv", ["cloudflare_tunnel.py", "--token", "test-session"]),
            patch("scripts.cloudflare_tunnel.run_tunnel", return_value=1) as tunnel,
        ):
            self.assertEqual(main(), 1)
        tunnel.assert_called_once_with("test-session")

    def test_url_timeout_terminates_process(self):
        process = Mock()
        process.stdout = io.StringIO()
        process.poll.return_value = None
        with (
            patch("scripts.cloudflare_tunnel.subprocess.Popen", return_value=process),
            patch("scripts.cloudflare_tunnel.time.monotonic", side_effect=[0, 61, 61, 61, 61]),
            patch("sys.stderr", new_callable=io.StringIO) as errors,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(run_tunnel("test-session"), 1)
        self.assertIn("within 60 seconds", errors.getvalue())
        process.terminate.assert_called_once()
        self.assertTrue(process.stdout.closed)

    def test_interrupt_displays_matching_token_and_kills_unresponsive_process(self):
        process = Mock()
        process.stdout = io.StringIO()
        process.poll.return_value = None
        process.wait.side_effect = [subprocess.TimeoutExpired("cloudflared", 5), 0]
        with (
            patch("scripts.cloudflare_tunnel.subprocess.Popen", return_value=process),
            patch("scripts.cloudflare_tunnel.queue.Queue") as queue_type,
            patch("scripts.cloudflare_tunnel.print_qr_code") as qr,
            redirect_stdout(io.StringIO()),
        ):
            queue_type.return_value.get.side_effect = [
                "INF | https://quiet-otter.trycloudflare.com |",
                KeyboardInterrupt,
            ]
            self.assertEqual(run_tunnel("test-session"), 0)
        qr.assert_called_once_with("https://quiet-otter.trycloudflare.com/phone-location?token=test-session")
        process.terminate.assert_called_once()
        process.kill.assert_called_once()
        self.assertTrue(process.stdout.closed)

    def test_cleanup_uses_only_remaining_time_and_does_not_close_an_active_reader(self):
        process, reader = Mock(), Mock()
        process.poll.return_value = None
        process.wait.side_effect = subprocess.TimeoutExpired("cloudflared", 1)
        reader.is_alive.return_value = True
        with (
            patch("scripts.cloudflare_tunnel.time.monotonic", side_effect=[18, 19, 20]),
            self.assertRaises(TunnelCleanupError),
        ):
            _stop_process(process, reader, deadline=20)
        self.assertEqual([call.kwargs["timeout"] for call in process.wait.call_args_list], [2, 1])
        process.kill.assert_called_once()
        reader.join.assert_called_once_with(timeout=0)
        process.stdout.close.assert_not_called()

    def test_extract_url_from_cloudflared_logs(self):
        self.assertEqual(
            extract_public_url("INF | https://quiet-otter.trycloudflare.com |"), "https://quiet-otter.trycloudflare.com"
        )
        for line in (
            "not ready",
            "http://quiet-otter.trycloudflare.com",
            "https://quiet-otter.trycloudflare.com.evil.example",
            "https://api.trycloudflare.com/tunnel",
            "https://www.trycloudflare.com",
            "https://quiet-otter.trycloudflare.com/path",
            "https://quiet-otter.trycloudflare.com?",
            "https://quiet-otter.trycloudflare.com#",
            "https://quiet-otter.trycloudflare.com:443",
            "https://user@quiet-otter.trycloudflare.com",
            "2026-12-06T11:00:00Z ERR https://quiet-otter.trycloudflare.com",
            "WRN https://quiet-otter.trycloudflare.com",
        ):
            self.assertIsNone(extract_public_url(line))

    def test_build_url_preserves_token(self):
        url = urlsplit(build_web_location_url("https://quiet-otter.trycloudflare.com", "a+b /?"))
        self.assertEqual(url.path, "/phone-location")
        self.assertEqual(parse_qs(url.query), {"token": ["a+b /?"]})

    def test_reject_invalid_base_url_or_empty_token(self):
        for url, token in (
            ("https://example.com", "token"),
            ("https://a.trycloudflare.com/location", "token"),
            ("https://a.trycloudflare.com", ""),
        ):
            with self.subTest(url=url, token=token), self.assertRaises(ValueError):
                build_web_location_url(url, token)

    def test_real_qr_can_encode_full_destination(self):
        url = build_web_location_url("https://quiet-otter.trycloudflare.com", "a" * 32)
        output = io.StringIO()
        with redirect_stdout(output):
            print_qr_code(url)
        self.assertGreater(len(output.getvalue().splitlines()), 10)
        self.assertNotIn("\x1b", output.getvalue())

    def test_missing_executable_reports_failure(self):
        with (
            patch("sys.argv", ["cloudflare_tunnel.py", "--token", "test-session"]),
            patch("scripts.cloudflare_tunnel.subprocess.Popen", side_effect=FileNotFoundError),
            patch("sys.stderr", new_callable=io.StringIO) as errors,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(main(), 1)
        self.assertIn("Could not start cloudflared", errors.getvalue())

    def test_interrupt_stops_tunnel_process(self):
        process = Mock()
        process.stdout = io.StringIO()
        process.poll.return_value = None
        with (
            patch("sys.argv", ["cloudflare_tunnel.py", "--token", "test-session"]),
            patch("scripts.cloudflare_tunnel.subprocess.Popen", return_value=process),
            patch("scripts.cloudflare_tunnel.queue.Queue") as queue_type,
            redirect_stdout(io.StringIO()),
        ):
            queue_type.return_value.get.side_effect = [
                "INF | https://quiet-otter.trycloudflare.com |",
                KeyboardInterrupt,
            ]
            self.assertEqual(main(), 0)
        process.terminate.assert_called_once()
        process.wait.assert_called_once_with(timeout=5)
        self.assertTrue(process.stdout.closed)

    def test_tunnel_exit_reports_failure_with_last_twenty_log_lines(self):
        process = Mock()
        process.stdout = io.StringIO()
        process.poll.return_value = 1
        process.wait.return_value = 1
        with (
            patch("sys.argv", ["cloudflare_tunnel.py", "--token", "test-session"]),
            patch("scripts.cloudflare_tunnel.subprocess.Popen", return_value=process),
            patch("scripts.cloudflare_tunnel.queue.Queue") as queue_type,
            patch("sys.stderr", new_callable=io.StringIO) as errors,
            redirect_stdout(io.StringIO()),
        ):
            lines = [
                f"ERR tunnel diagnostic {number:02d} test-session https://test.trycloudflare.com 2001:db8::1"
                for number in range(22)
            ]
            queue_type.return_value.get.side_effect = [*lines, None]
            self.assertEqual(main(), 1)
        self.assertIn("stopped unexpectedly", errors.getvalue())
        expected = [
            f"ERR tunnel diagnostic {number:02d} [redacted token] [redacted public URL] [redacted IP]"
            for number in range(2, 22)
        ]
        self.assertEqual(errors.getvalue().splitlines()[1:], ["Recent cloudflared output:", *expected])


if __name__ == "__main__":
    unittest.main()
