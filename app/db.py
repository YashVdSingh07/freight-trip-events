"""SQLite persistence layer and schema initialization."""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from typing import Iterator

DEFAULT_DB_PATH = os.environ.get("FREIGHT_DB_PATH", "freight_events.db")

SEED_CATALOGUE = (
    (1, "demand_entry_recorded", "Demand Entry Recorded", 1, 1, 0, 0, None),
    (2, "shipment_id_generated", "Shipment ID Generated", 1, 1, 0, 0, None),
    (3, "carrier_selected", "Carrier Selected", 1, 1, 0, 0, None),
    (4, "capacity_lock_confirmed", "Capacity Lock Confirmed", 1, 1, 0, 1, None),
    (5, "vehicle_assigned", "Vehicle Assigned", 1, 1, 0, 0, "vehicle_no"),
    (6, "gate_entry_recorded", "Gate Entry Recorded", 1, 1, 0, 0, "gate_register_no"),
    (7, "loading_completed", "Loading Completed", 1, 1, 1, 0, "quantity"),
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS catalogue (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    seq_order INTEGER NOT NULL UNIQUE,
    in_sequence INTEGER NOT NULL DEFAULT 1,
    active INTEGER NOT NULL DEFAULT 1,
    repeatable INTEGER NOT NULL DEFAULT 0,
    requires_agreement INTEGER NOT NULL DEFAULT 0,
    required_attr TEXT
);

CREATE TABLE IF NOT EXISTS trips (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    origin TEXT NOT NULL,
    destination TEXT NOT NULL,
    planned_start TEXT,
    planned_end TEXT,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
    created_at TEXT NOT NULL,
    closed_at TEXT
);

CREATE TABLE IF NOT EXISTS agreements (
    trip_id INTEGER PRIMARY KEY REFERENCES trips(id) ON DELETE CASCADE,
    delivery_date TEXT NOT NULL,
    terms TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trip_id INTEGER NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    event_code TEXT NOT NULL REFERENCES catalogue(code),
    seq_order INTEGER NOT NULL,
    occurred_at TEXT NOT NULL,
    occurred_at_us INTEGER NOT NULL,
    recorded_at TEXT NOT NULL,
    recorded_by TEXT NOT NULL DEFAULT 'system',
    attributes TEXT NOT NULL DEFAULT '{}',
    occurrence_id TEXT,
    gate_register_no TEXT,
    request_id TEXT,
    request_fingerprint TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_events_once_per_trip
    ON events(trip_id, event_code)
    WHERE event_code != 'loading_completed';

CREATE UNIQUE INDEX IF NOT EXISTS idx_events_occurrence
    ON events(trip_id, event_code, occurrence_id)
    WHERE occurrence_id IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS idx_events_gate_register_no
    ON events(gate_register_no COLLATE NOCASE)
    WHERE gate_register_no IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS idx_events_request_id
    ON events(request_id)
    WHERE request_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_events_trip_order
    ON events(trip_id, seq_order, id);
"""


class Database:
    """Thin SQLite wrapper configured for strict foreign keys and safe transactions."""

    def __init__(self, db_path: str = DEFAULT_DB_PATH) -> None:
        self.db_path = db_path
        self.initialize()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 10000;")
        return conn

    def initialize(self) -> None:
        parent_dir = os.path.dirname(os.path.abspath(self.db_path))
        if parent_dir and not os.path.exists(parent_dir):
            os.makedirs(parent_dir, exist_ok=True)
        conn = self.connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.executescript(SCHEMA_SQL)
            conn.execute("BEGIN IMMEDIATE;")
            conn.executemany(
                """
                INSERT OR IGNORE INTO catalogue
                    (seq_order, code, name, in_sequence, active, repeatable, requires_agreement, required_attr)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                SEED_CATALOGUE,
            )
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()
