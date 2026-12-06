"""Validate and persist raw measurements using SQLite."""

import math
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_DB_PATH = Path(__file__).resolve().parents[1] / "measurements.db"

# Column, source path, SQL type, minimum, maximum, required. This is also the validation schema.
FIELDS = [
    ("latitude", "location.latitude", "REAL", -90, 90, True),
    ("longitude", "location.longitude", "REAL", -180, 180, True),
    ("location_sent_at", "location.sent_at", "TEXT", None, None, True),
    ("location_received_at", "location.received_at", "TEXT", None, None, True),
    ("location_type", "location.location_type", "TEXT", None, None, True),
    ("location_name", "location.location_name", "TEXT", None, None, True),
    ("location_detail", "location.location_detail", "TEXT", None, None, True),
    ("attempt_count", None, "INTEGER", 1, 1, True),
]
for name, kind, low, high, required in (
    ("ssid", "TEXT", None, None, False),
    ("ssid_hex", "TEXT", None, None, True),
    ("bssid", "TEXT", None, None, True),
    ("signal_quality_percent", "INTEGER", 0, 100, False),
    ("rssi_dbm", "INTEGER", None, None, False),
    ("channel", "INTEGER", 1, None, False),
    ("frequency_khz", "INTEGER", 1, None, False),
    ("captured_at", "TEXT", None, None, False),
):
    FIELDS.append((f"wifi_{name}", f"wifi.{name}", kind, low, high, required))
FIELDS.append(("speedtest_timestamp", "speedtest.timestamp", "TEXT", None, None, False))
for name in ("latency", "jitter", "low", "high"):
    column = {"latency": "latency", "jitter": "jitter", "low": "latency_low", "high": "latency_high"}[name]
    FIELDS.append((f"idle_{column}", f"speedtest.ping.{name}", "REAL", 0, None, False))
for direction in ("download", "upload"):
    for name in ("bandwidth", "bytes", "elapsed"):
        FIELDS.append((f"{direction}_{name}", f"speedtest.{direction}.{name}", "INTEGER", 0, None, name == "bandwidth"))
    for name, column in (
        ("iqm", "loaded_latency"),
        ("jitter", "loaded_jitter"),
        ("low", "latency_low"),
        ("high", "latency_high"),
    ):
        FIELDS.append((f"{direction}_{column}", f"speedtest.{direction}.latency.{name}", "REAL", 0, None, False))
FIELDS.extend(
    [
        ("packet_loss", "speedtest.packetLoss", "REAL", 0, 100, False),
        ("server_id", "speedtest.server.id", "INTEGER", 1, None, False),
        ("server_name", "speedtest.server.name", "TEXT", None, None, False),
        ("server_location", "speedtest.server.location", "TEXT", None, None, False),
    ]
)
TIME_COLUMNS = {"location_sent_at", "location_received_at", "wifi_captured_at", "speedtest_timestamp"}
CHECKS = (
    "CHECK (location_type IN ('inside', 'outside'))",
    "CHECK (latitude BETWEEN -90 AND 90)",
    "CHECK (longitude BETWEEN -180 AND 180)",
    "CHECK (length(trim(location_name)) BETWEEN 1 AND 200)",
    "CHECK (length(trim(location_detail)) BETWEEN 1 AND 500)",
    "CHECK (attempt_count >= 1)",
)


class StorageError(RuntimeError):
    """A storage failure with a known or uncertain persistence outcome."""

    def __init__(self, message, outcome="not saved", row_id=None):
        super().__init__(message)
        self.outcome = outcome
        self.row_id = row_id


def _validate_record(record):
    if not isinstance(record, dict) or set(record) - {field[0] for field in FIELDS}:
        raise ValueError("Measurement record has an invalid column set.")
    result = {}
    for column, path, kind, low, high, required in FIELDS:
        value = record.get(column)
        label = path or column
        if value is None:
            if required:
                raise ValueError(f"{label}: missing value")
            result[column] = None
            continue
        try:
            if kind == "INTEGER":
                valid = type(value) is int and -(2**63) <= value < 2**63
            elif kind == "REAL":
                valid = (type(value) is int and -(2**63) <= value < 2**63) or (
                    type(value) is float and math.isfinite(value)
                )
            else:
                valid = isinstance(value, str)
            if not valid or (low is not None and value < low) or (high is not None and value > high):
                raise ValueError("invalid type or range")
            if column in TIME_COLUMNS:
                # Require a date AND a time, rather than accepting date-only ISO variants.
                if not re.match(r"^\d{4}-\d\d-\d\d[T ]\d\d:\d\d", value):
                    raise ValueError("expected ISO date and time")
                timestamp = datetime.fromisoformat(value)
                if timestamp.tzinfo is None:
                    raise ValueError("timezone required")
                value = timestamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            if column == "location_type" and value not in ("inside", "outside"):
                raise ValueError("expected inside or outside")
            if column in ("location_name", "location_detail"):
                limit = 200 if column == "location_name" else 500
                if value != value.strip():
                    raise ValueError("leading or trailing whitespace is not allowed")
                if not 1 <= len(value) <= limit or "\0" in value:
                    raise ValueError("invalid length or NUL")
            if column in ("server_name", "server_location") and (not value.strip() or "\0" in value):
                raise ValueError("nonblank text required")
            if column == "wifi_bssid" and not re.fullmatch(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", value):
                raise ValueError("expected six-byte BSSID")
        except (ValueError, TypeError, OverflowError) as exc:
            raise ValueError(f"{label}: {exc}") from exc
        result[column] = value
    try:
        hex_value = result["wifi_ssid_hex"]
        if not re.fullmatch(r"(?:[0-9a-fA-F]{2}){0,32}", hex_value):
            raise ValueError("Expected up to 32 bytes in hex")
        ssid = result["wifi_ssid"]
        if ssid is not None and ssid.encode("utf-8") != bytes.fromhex(hex_value):
            raise ValueError("SSID bytes and hex must match")
    except (ValueError, UnicodeError) as exc:
        raise ValueError(f"wifi.ssid / wifi.ssid_hex: {exc}") from exc
    return result


def prepare_measurement(measurement) -> dict:
    """Return validated columns without modifying the acquired dictionaries."""
    record = {}
    for column, path, *_ in FIELDS:
        value = measurement
        if path is None:
            value = 1
        else:
            for part in path.split("."):
                if value is None:
                    break
                if not isinstance(value, dict):
                    raise ValueError(f"{path}: invalid parent dictionary")
                value = value.get(part)
        record[column] = value
    return _validate_record(record)


def _table_definition(table, version):
    columns = ["id INTEGER PRIMARY KEY NOT NULL"]
    for column, _, kind, _, _, required in FIELDS:
        constraint = " NOT NULL" if version == 1 or required else ""
        columns.append(f"{column} {kind}{constraint}")
    return f"CREATE TABLE {table} (" + ", ".join(columns + list(CHECKS)) + ")"


def _check_schema(connection, version=2):
    actual_version = connection.execute("PRAGMA user_version").fetchone()[0]
    definition = connection.execute(
        "SELECT sql FROM sqlite_schema WHERE type='table' AND name='measurements'"
    ).fetchone()
    expected = _table_definition("measurements", version)
    # ALTER TABLE quotes the destination name when it rewrites sqlite_schema.
    actual = definition[0].replace('"measurements"', "measurements", 1) if definition is not None else None
    if actual_version != version or actual != expected:
        raise ValueError("Incompatible measurement database schema or user_version.")


def _migrate_database(connection):
    _check_schema(connection, 1)
    objects = connection.execute(
        "SELECT name FROM sqlite_schema WHERE name != 'measurements' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    if objects:
        raise ValueError("Additional database objects prevent a safe measurement migration.")
    connection.execute(_table_definition("measurements_v2", 2))
    columns = ", ".join(["id", *(field[0] for field in FIELDS)])
    connection.execute(f"INSERT INTO measurements_v2 ({columns}) SELECT {columns} FROM measurements")
    source = f"SELECT {columns} FROM measurements"
    target = f"SELECT {columns} FROM measurements_v2"
    count = connection.execute(
        "SELECT (SELECT count(*) FROM measurements) = (SELECT count(*) FROM measurements_v2)"
    ).fetchone()[0]
    if not count or connection.execute(f"{source} EXCEPT {target}").fetchone() is not None:
        raise ValueError("Migrated measurement rows do not match the original rows.")
    connection.execute("DROP TABLE measurements")
    connection.execute("ALTER TABLE measurements_v2 RENAME TO measurements")
    connection.execute("PRAGMA user_version=2")


def _close(connection, original_error=False):
    try:
        connection.close()
    except BaseException:
        if not original_error:
            raise


def initialize_database(path=DEFAULT_DB_PATH) -> None:
    """Prepare a compatible database and release its write lock before acquisition."""
    connection = sqlite3.connect(path, timeout=5.0)
    migration_committing = False
    try:
        connection.execute("BEGIN IMMEDIATE")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        tables = connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        if version == 0 and not tables:
            connection.execute(_table_definition("measurements", 2))
            connection.execute("PRAGMA user_version=2")
        elif version == 1:
            _migrate_database(connection)
        _check_schema(connection)
        migration_committing = version == 1
        connection.commit()
        _close(connection)
    except BaseException as exc:
        try:
            connection.rollback()
        except BaseException:
            pass
        _close(connection, original_error=True)
        if migration_committing:
            message = (
                "Database migration interrupted or failed during commit or close. Check the database before retrying."
            )
            if isinstance(exc, KeyboardInterrupt):
                raise KeyboardInterrupt(message) from exc
            raise RuntimeError(message) from exc
        raise


def save_measurement(record, path=DEFAULT_DB_PATH) -> int:
    """Insert once; report persistence outcome even when commit or close fails."""
    record = _validate_record(record)
    connection = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=rw", uri=True, timeout=5.0)
    committing = False
    committed = False
    row_id = None
    try:
        connection.execute("BEGIN IMMEDIATE")
        _check_schema(connection)
        columns = list(record)
        cursor = connection.execute(
            "INSERT INTO measurements (" + ", ".join(columns) + ") VALUES (" + ", ".join("?" for _ in columns) + ")",
            [record[column] for column in columns],
        )
        row_id = cursor.lastrowid
        committing = True
        connection.commit()
        committed = True
    except BaseException as exc:
        outcome = "saved" if committed else ("unknown" if committing else "not saved")
        try:
            connection.rollback()
            if isinstance(exc, sqlite3.Error) and getattr(exc, "sqlite_errorcode", None) in (
                sqlite3.SQLITE_BUSY,
                sqlite3.SQLITE_LOCKED,
                sqlite3.SQLITE_CONSTRAINT,
            ):
                outcome = "not saved"
        except BaseException:
            outcome = "unknown"
        _close(connection, original_error=True)
        if isinstance(exc, KeyboardInterrupt):
            # Keep interruption semantics while carrying the commit outcome to the caller.
            exc.outcome = outcome
            exc.row_id = row_id if committed else None
            raise
        raise StorageError(str(exc), outcome) from exc
    try:
        _close(connection)
    except KeyboardInterrupt as exc:
        exc.outcome = "saved"
        exc.row_id = row_id
        raise
    except Exception as exc:
        raise StorageError(str(exc), "saved" if committed else "unknown", row_id) from exc
    return row_id
