import http.client
import io
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from scripts import measurement_probe as probe
from src.phone_location_server import PhoneLocationServer

METADATA = {"location_type": "inside", "location_name": "Example Hall", "location_detail": "2nd floor"}
LOCATION = {
    **METADATA,
    "latitude": 40.42,
    "longitude": -86.91,
    "sent_at": "2026-11-04T12:00:00Z",
    "received_at": "2026-11-04T12:00:01Z",
}
WIFI = {
    "ssid": "test",
    "ssid_hex": "74657374",
    "bssid": "01:23:45:67:89:ab",
    "signal_quality_percent": 80,
    "rssi_dbm": -51,
    "channel": 36,
    "frequency_khz": 5180000,
    "captured_at": "2026-11-04T12:00:02Z",
}
SPEEDTEST = {
    "timestamp": "2026-11-04T12:00:05Z",
    "packetLoss": 0,
    "ping": {"latency": 1.5, "jitter": 0.2, "low": 1, "high": 2},
    "download": {
        "bandwidth": 12345,
        "bytes": 23456,
        "elapsed": 1000,
        "latency": {"iqm": 3.5, "jitter": 0.5, "low": 2, "high": 4},
    },
    "upload": {
        "bandwidth": 5432,
        "bytes": 6543,
        "elapsed": 2000,
        "latency": {"iqm": 4.5, "jitter": 0.6, "low": 3, "high": 5},
    },
    "server": {"id": 123, "name": "Server", "location": "City"},
}


class InboxTests(unittest.TestCase):
    def test_deadline_starts_at_qr_and_expires_at_boundary(self):
        inbox = probe.LocationInbox()
        with patch.object(probe.time, "monotonic", return_value=100):
            self.assertIsNone(inbox.check())
            self.assertIsNone(inbox.deadline)
            inbox.on_ready()
            self.assertEqual(inbox.deadline, 280)
        with patch.object(probe.time, "monotonic", return_value=279.999):
            self.assertIsNone(inbox.check())
        with patch.object(probe.time, "monotonic", return_value=280):
            self.assertFalse(inbox.accept(LOCATION))
            with self.assertRaisesRegex(RuntimeError, "Timed out"):
                inbox.check()

    def test_before_boundary_and_early_acceptance_are_retained(self):
        for early in (False, True):
            with self.subTest(early=early):
                inbox = probe.LocationInbox()
                with patch.object(probe.time, "monotonic", return_value=100):
                    if not early:
                        inbox.on_ready()
                    self.assertTrue(inbox.accept(LOCATION))
                    inbox.on_ready()
                with patch.object(probe.time, "monotonic", return_value=1000):
                    self.assertEqual(inbox.check(), LOCATION)
                self.assertFalse(inbox.accept(LOCATION | {"latitude": 0}))

    def test_concurrent_accepts_choose_exactly_one(self):
        inbox = probe.LocationInbox()
        barrier = threading.Barrier(3)
        accepted = []

        def send(latitude):
            barrier.wait(timeout=2)
            accepted.append(inbox.accept(LOCATION | {"latitude": latitude}))

        threads = [threading.Thread(target=send, args=(value,)) for value in (1, 2)]
        for thread in threads:
            thread.start()
        barrier.wait(timeout=2)
        for thread in threads:
            thread.join(timeout=2)
        self.assertEqual(sorted(accepted), [False, True])
        self.assertIn(inbox.check()["latitude"], (1, 2))


class MeasurementTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db_path = Path(temporary.name) / "measurements.db"
        db_patch = patch.object(probe, "DEFAULT_DB_PATH", self.db_path)
        db_patch.start()
        self.addCleanup(db_patch.stop)
        self.wifi_patch = patch.object(probe, "get_wifi_info", return_value=WIFI.copy())
        self.wifi = self.wifi_patch.start()
        self.addCleanup(self.wifi_patch.stop)
        self.servers = []
        self.stops = []
        self.output = io.StringIO()
        self.errors = io.StringIO()

    def make_server(self, address, handler):
        server = PhoneLocationServer(("127.0.0.1", 0), handler)
        self.servers.append(server)
        return server

    def post(self, data):
        server = self.servers[0]
        connection = http.client.HTTPConnection(*server.server_address, timeout=2)
        try:
            connection.request(
                "POST", f"/location?token={server.token}", json.dumps(data), {"Content-Type": "application/json"}
            )
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def good_post(self):
        return self.post(
            {"latitude": "40.42", "longitude": "-86.91", "sent_at": "2026-11-04T07:00:00-05:00", **METADATA}
        )

    def successful_tunnel(self, token, *, stop_event, on_ready, cleanup_deadline):
        self.stops.append(stop_event)
        self.assertEqual(token, self.servers[0].token)
        on_ready()
        self.assertEqual(self.good_post(), (200, {"status": "ok"}))
        if not stop_event.wait(3):
            raise RuntimeError("Test tunnel was not stopped")
        return 0

    def run_main(self, tunnel=None, speedtest=None, argv=()):
        self.servers = []
        self.stops = []
        with (
            patch.object(probe, "PhoneLocationServer", side_effect=self.make_server),
            patch.object(probe, "run_tunnel", side_effect=tunnel or self.successful_tunnel),
            patch.object(probe, "run_speedtest", side_effect=speedtest) as speed,
            redirect_stdout(self.output),
            redirect_stderr(self.errors),
        ):
            if speedtest is None:
                speed.return_value = SPEEDTEST
            code = probe.main(argv)
        for server in self.servers:
            self.assertEqual(server.socket.fileno(), -1)
        for stop in self.stops:
            self.assertTrue(stop.is_set())
        return code, speed

    def combined(self):
        text = self.output.getvalue()
        return json.loads(text[text.index("{\n") :])

    def row_count(self):
        connection = sqlite3.connect(self.db_path)
        try:
            return connection.execute("SELECT count(*) FROM measurements").fetchone()[0]
        finally:
            connection.close()

    def test_database_preparation_precedes_all_acquisition(self):
        with (
            patch.object(probe, "initialize_database", side_effect=OSError("read only")),
            patch.object(probe, "PhoneLocationServer") as server,
            patch.object(probe, "run_tunnel") as tunnel,
            patch.object(probe, "run_speedtest") as speed,
            redirect_stderr(self.errors),
        ):
            self.assertEqual(probe.main(), 1)
        server.assert_not_called()
        tunnel.assert_not_called()
        speed.assert_not_called()
        self.assertIn("Database preparation", self.errors.getvalue())
        self.assertFalse(self.db_path.exists())

    def test_validation_failure_has_no_saved_row_or_rescue_json(self):
        for value in (None, {}, SPEEDTEST | {"packetLoss": "bad"}):
            self.output = io.StringIO()
            self.errors = io.StringIO()
            code, _ = self.run_main(speedtest=lambda: value)
            self.assertEqual(code, 1)
            self.assertIn("Measurement validation", self.errors.getvalue())
            self.assertNotIn('"attempt_count":', self.output.getvalue())
            self.assertEqual(self.row_count(), 0)

    def test_missing_fields_are_explicit_in_json_and_saved_as_null(self):
        code, _ = self.run_main(speedtest=lambda: SPEEDTEST | {"ping": None, "packetLoss": None})
        self.assertEqual(code, 0)
        self.assertIsNone(self.combined()["speedtest"]["ping"]["latency"])
        self.assertEqual(self.row_count(), 1)
        self.assertIn("speedtest.ping.latency", self.errors.getvalue())
        connection = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(
                connection.execute("SELECT idle_latency, packet_loss FROM measurements").fetchone(), (None, None)
            )
        finally:
            connection.close()

    def test_tunnel_cleanup_failure_after_acceptance_retains_saved_data(self):
        def tunnel(token, *, stop_event, on_ready, cleanup_deadline):
            on_ready()
            self.assertEqual(self.good_post()[0], 200)
            raise probe.TunnelCleanupError("reader did not stop")

        code, _ = self.run_main(tunnel)
        self.assertEqual(code, 1)
        self.assertEqual(self.combined()["speedtest"], SPEEDTEST)
        self.assertEqual(self.row_count(), 1)
        self.assertIn("Data saved; cleanup failed", self.errors.getvalue())

    def test_serialization_exception_after_validation_prevents_save(self):
        dumps = json.dumps

        def failing_dumps(*args, **kwargs):
            if "indent" in kwargs:
                raise ValueError("serialization failed")
            return dumps(*args, **kwargs)

        with patch.object(probe.json, "dumps", side_effect=failing_dumps):
            code, _ = self.run_main()
        self.assertEqual(code, 1)
        self.assertEqual(self.row_count(), 0)
        self.assertIn("JSON serialization", self.errors.getvalue())

    def test_save_occurs_once_after_validation_before_cleanup(self):
        order = []
        prepare = probe.prepare_measurement
        save = probe.save_measurement

        def validate(measurement):
            order.append("validation")
            return prepare(measurement)

        def persist(record, path):
            self.assertFalse(self.stops[0].is_set())
            self.assertNotEqual(self.servers[0].socket.fileno(), -1)
            order.append("save")
            return save(record, path)

        with (
            patch.object(probe, "prepare_measurement", side_effect=validate),
            patch.object(probe, "save_measurement", side_effect=persist) as saving,
        ):
            code, _ = self.run_main()
        self.assertEqual(code, 0)
        saving.assert_called_once()
        self.assertEqual(order, ["validation", "save"])
        self.assertEqual(self.row_count(), 1)

    def test_database_save_failure_rescues_complete_json_and_interrupt_does_not(self):
        for error, expected, message in (
            (OSError("locked"), 1, "DB not saved"),
            (probe.StorageError("commit IO", "unknown"), 1, "outcome unknown"),
            (KeyboardInterrupt(), 130, "interrupted"),
        ):
            self.output = io.StringIO()
            self.errors = io.StringIO()
            with patch.object(probe, "save_measurement", side_effect=error) as saving:
                code, _ = self.run_main()
            self.assertEqual(code, expected)
            saving.assert_called_once()
            self.assertIn(message, self.errors.getvalue())
            self.assertEqual(self.row_count(), 0)
            if expected == 1:
                self.assertEqual(self.combined()["speedtest"], SPEEDTEST)
                self.assertEqual(self.combined()["attempt_count"], 1)
            else:
                self.assertNotIn('"attempt_count":', self.output.getvalue())

    def test_post_commit_display_failure_reports_saved_without_retry(self):
        class BrokenDisplay(io.StringIO):
            def write(self, text):
                if text.startswith("{\n"):
                    raise OSError("display unavailable")
                return super().write(text)

        self.output = BrokenDisplay()
        with patch.object(probe, "save_measurement", wraps=probe.save_measurement) as saving:
            code, _ = self.run_main()
        self.assertEqual(code, 1)
        saving.assert_called_once()
        self.assertEqual(self.row_count(), 1)
        self.assertIn("data saved", self.errors.getvalue().lower())
        self.assertNotIn("not saved", self.errors.getvalue())

    def test_success_http_response_and_full_result(self):
        def speedtest():
            self.assertTrue(self.servers[0].on_location_responded.__self__.is_set())
            return SPEEDTEST

        code, speed = self.run_main(speedtest=speedtest)
        self.assertEqual(code, 0)
        speed.assert_called_once_with()
        result = self.combined()
        self.assertEqual(result["speedtest"], SPEEDTEST)
        self.assertEqual(result["location"]["sent_at"], LOCATION["sent_at"])
        self.assertEqual(result["location"]["latitude"], 40.42)
        self.assertEqual(set(result), {"location", "wifi", "speedtest", "attempt_count"})
        self.assertEqual(result["attempt_count"], 1)
        with sqlite3.connect(self.db_path) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM measurements").fetchone()[0], 1)
        connection.close()
        self.assertIn(str(self.db_path), self.errors.getvalue())
        self.assertIn("row ID 1", self.errors.getvalue())
        self.assertEqual(result["wifi"], self.wifi.return_value)
        self.assertEqual(self.output.getvalue().count('{\n  "location":'), 1)
        self.assertNotIn(self.servers[0].token, json.dumps(result))

    def test_browser_json_follows_existing_measurement_flow(self):
        def tunnel(token, *, stop_event, on_ready, cleanup_deadline):
            self.stops.append(stop_event)
            on_ready()
            self.assertEqual(
                self.post({"latitude": 40.42, "longitude": -86.91, "sent_at": "2026-11-07T12:00:00.000Z", **METADATA}),
                (200, {"status": "ok"}),
            )
            stop_event.wait(3)
            return 0

        code, speed = self.run_main(tunnel=tunnel, argv=())
        self.assertEqual(code, 0)
        self.wifi.assert_called_once()
        speed.assert_called_once()
        result = self.combined()
        self.assertEqual(result["location"]["latitude"], 40.42)
        self.assertEqual(set(result), {"location", "wifi", "speedtest", "attempt_count"})
        for field, value in METADATA.items():
            self.assertEqual(result["location"][field], value)

    def test_missing_metadata_does_not_start_measurement_before_correct_resend(self):
        def tunnel(token, *, stop_event, on_ready, cleanup_deadline):
            self.stops.append(stop_event)
            on_ready()
            self.assertEqual(
                self.post({"latitude": 40.42, "longitude": -86.91, "sent_at": LOCATION["sent_at"]})[0], 400
            )
            self.wifi.assert_not_called()
            self.assertEqual(self.good_post()[0], 200)
            stop_event.wait(3)
            return 0

        code, speed = self.run_main(tunnel=tunnel)
        self.assertEqual(code, 0)
        self.wifi.assert_called_once()
        speed.assert_called_once()
        self.assertEqual(len(self.combined()["location"]), 7)

    def test_wifi_runs_after_response_and_before_speedtest(self):
        order = []

        def wifi():
            self.assertTrue(self.servers[0].on_location_responded.__self__.is_set())
            order.append("wifi")
            return WIFI.copy()

        def speedtest():
            order.append("speedtest")
            return SPEEDTEST

        self.wifi.side_effect = wifi
        code, speed = self.run_main(speedtest=speedtest)
        self.assertEqual(code, 0)
        self.assertEqual(order, ["wifi", "speedtest"])
        self.wifi.assert_called_once()
        self.assertEqual(self.combined()["wifi"], WIFI)

    def test_wifi_failures_and_interrupt_do_not_run_speedtest(self):
        for error, code in (
            (RuntimeError("Multiple adapters"), 1),
            (RuntimeError("Access denied"), 1),
            (KeyboardInterrupt(), 130),
        ):
            with self.subTest(error=error):
                self.output = io.StringIO()
                self.wifi.side_effect = error
                actual, speed = self.run_main()
                self.assertEqual(actual, code)
                speed.assert_not_called()
                self.assertNotIn('"location":', self.output.getvalue())

    def test_invalid_then_valid_and_duplicate_http(self):
        statuses = []

        def tunnel(token, *, stop_event, on_ready, cleanup_deadline):
            self.stops.append(stop_event)
            on_ready()
            statuses.append(self.post({})[0])
            statuses.append(self.good_post()[0])
            statuses.append(self.good_post()[0])
            stop_event.wait(3)
            return 0

        def speedtest():
            # Wait for the duplicate request to finish before cleanup.
            for _ in range(100):
                if len(statuses) == 3:
                    return SPEEDTEST
                threading.Event().wait(0.005)
            raise RuntimeError("Duplicate request did not complete")

        code, speed = self.run_main(tunnel, speedtest)
        self.assertEqual(code, 0)
        self.assertEqual(statuses, [400, 200, 409])
        speed.assert_called_once()

    def test_timeout_does_not_run_speedtest(self):
        def tunnel(token, *, stop_event, on_ready, cleanup_deadline):
            self.stops.append(stop_event)
            on_ready()
            stop_event.wait(3)
            return 0

        with patch.object(probe, "LOCATION_TIMEOUT", 0):
            code, speed = self.run_main(tunnel)
        self.assertEqual(code, 1)
        speed.assert_not_called()
        self.wifi.assert_not_called()
        self.assertIn("Timed out", self.errors.getvalue())

    def test_tunnel_exit_or_exception_before_acceptance_fails(self):
        for error in (None, RuntimeError("tunnel failed")):
            with self.subTest(error=error):

                def tunnel(token, *, stop_event, on_ready, cleanup_deadline):
                    self.stops.append(stop_event)
                    if error:
                        raise error
                    return 1

                code, speed = self.run_main(tunnel)
                self.assertEqual(code, 1)
                speed.assert_not_called()

    def test_tunnel_exit_after_acceptance_warns_but_succeeds(self):
        def tunnel(token, *, stop_event, on_ready, cleanup_deadline):
            self.stops.append(stop_event)
            on_ready()
            self.assertEqual(self.good_post()[0], 200)
            return 1

        code, speed = self.run_main(tunnel)
        self.assertEqual(code, 0)
        speed.assert_called_once()
        self.assertIn("Warning", self.errors.getvalue())

    def test_speedtest_error_and_interrupt_do_not_output_json(self):
        for error, expected in ((RuntimeError("speedtest failed"), 1), (KeyboardInterrupt(), 130)):
            with self.subTest(error=error):
                self.output = io.StringIO()
                code, speed = self.run_main(speedtest=Mock(side_effect=error))
                self.assertEqual(code, expected)
                speed.assert_called_once()
                self.assertNotIn('"location":', self.output.getvalue())

    def test_serialization_failure_is_not_success(self):
        code, speed = self.run_main(speedtest=lambda: {"download": float("nan")})
        self.assertEqual(code, 1)
        self.assertNotIn('"location":', self.output.getvalue())

    def test_bind_failure_does_not_start_tunnel_or_speedtest(self):
        with (
            patch.object(probe, "PhoneLocationServer", side_effect=OSError("Port in use")),
            patch.object(probe, "run_tunnel") as tunnel,
            patch.object(probe, "run_speedtest") as speed,
            redirect_stderr(self.errors),
        ):
            self.assertEqual(probe.main(), 1)
        tunnel.assert_not_called()
        speed.assert_not_called()
        self.assertEqual(
            self.errors.getvalue(),
            "Port 8765 is in use or has not yet been released, so wait a moment and try again.\n",
        )

    def test_interrupt_while_waiting_stops_tunnel_and_skips_speedtest(self):
        def tunnel(token, *, stop_event, on_ready, cleanup_deadline):
            self.stops.append(stop_event)
            stop_event.wait(3)
            return 0

        with patch.object(probe.LocationInbox, "check", side_effect=KeyboardInterrupt):
            code, speed = self.run_main(tunnel)
        self.assertEqual(code, 130)
        speed.assert_not_called()
        self.assertNotIn('"location":', self.output.getvalue())

    def test_partial_thread_start_failure_releases_resources(self):
        original_start = threading.Thread.start
        for failed_name in ("measurement-http", "measurement-tunnel"):

            def start(thread):
                if thread.name == failed_name:
                    raise RuntimeError("Thread start failed")
                return original_start(thread)

            with self.subTest(failed_name=failed_name), patch.object(threading.Thread, "start", start):
                code, speed = self.run_main()
                self.assertEqual(code, 1)
                speed.assert_not_called()

    def test_cleanup_error_retains_saved_data_and_json(self):
        original_close = PhoneLocationServer.server_close

        def close(server):
            original_close(server)
            raise OSError("close failed")

        with patch.object(PhoneLocationServer, "server_close", close):
            # run_main additionally checks port reuse with a context manager,
            # so call main directly here and check its server independently.
            with (
                patch.object(probe, "PhoneLocationServer", side_effect=self.make_server),
                patch.object(probe, "run_tunnel", side_effect=self.successful_tunnel),
                patch.object(probe, "run_speedtest", return_value=SPEEDTEST),
                redirect_stdout(self.output),
                redirect_stderr(self.errors),
            ):
                self.assertEqual(probe.main(), 1)
        self.assertEqual(self.combined()["speedtest"], SPEEDTEST)
        self.assertEqual(self.row_count(), 1)
        self.assertIn("Data saved; cleanup failed", self.errors.getvalue())
        self.assertTrue(self.stops[0].is_set())

    def test_interrupt_during_cleanup_keeps_saved_data_and_returns_130(self):
        original_close = PhoneLocationServer.server_close

        def close(server):
            original_close(server)
            raise KeyboardInterrupt

        with patch.object(PhoneLocationServer, "server_close", close):
            code, _ = self.run_main()
        self.assertEqual(code, 130)
        self.assertEqual(self.row_count(), 1)
        self.assertEqual(self.combined()["speedtest"], SPEEDTEST)
        self.assertIn("Database saved", self.errors.getvalue())
        self.assertIn("Cleanup interrupted", self.errors.getvalue())

    def test_interrupt_after_commit_keeps_saved_data_and_reports_outcome(self):
        save = probe.save_measurement

        def interrupt(record, path):
            row_id = save(record, path)
            error = KeyboardInterrupt()
            error.outcome = "saved"
            error.row_id = row_id
            raise error

        with patch.object(probe, "save_measurement", side_effect=interrupt):
            code, _ = self.run_main()
        self.assertEqual(code, 130)
        self.assertEqual(self.row_count(), 1)
        self.assertIn("DB saved", self.errors.getvalue())
        self.assertNotIn('"attempt_count":', self.output.getvalue())

    def test_two_simultaneous_posts_accept_only_one(self):
        completed = threading.Event()
        statuses = []

        def tunnel(token, *, stop_event, on_ready, cleanup_deadline):
            self.stops.append(stop_event)
            on_ready()
            barrier = threading.Barrier(3)

            def send(latitude):
                barrier.wait(timeout=2)
                statuses.append(
                    self.post(
                        {"latitude": latitude, "longitude": "-86.91", "sent_at": LOCATION["sent_at"], **METADATA}
                    )[0]
                )

            workers = [threading.Thread(target=send, args=(value,)) for value in ("1", "2")]
            try:
                for worker in workers:
                    worker.start()
                barrier.wait(timeout=2)
                for worker in workers:
                    worker.join(timeout=2)
                completed.set()
                stop_event.wait(3)
                return 0
            finally:
                for worker in workers:
                    if worker.ident is not None:
                        worker.join(timeout=2)

        def speedtest():
            if not completed.wait(2):
                raise RuntimeError("Concurrent posts did not finish")
            return SPEEDTEST

        code, speed = self.run_main(tunnel, speedtest)
        self.assertEqual(code, 0)
        self.assertEqual(sorted(statuses), [200, 409])
        speed.assert_called_once()
        self.assertIn(self.combined()["location"]["latitude"], (1, 2))


if __name__ == "__main__":
    unittest.main()
