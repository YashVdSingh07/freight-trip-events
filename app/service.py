"""Domain rules and transactional operations for freight trip events."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import sqlite3
from datetime import timedelta
from typing import Any

from app.db import Database
from app.time_utils import (
    CLOCK_SKEW_SECONDS,
    TimestampValidationError,
    format_ist_csv,
    format_utc,
    now_utc,
    parse_iso_date,
    parse_iso_datetime,
    to_epoch_us,
)


class ApiError(Exception):
    """Domain or validation error mapped directly to an HTTP JSON error response."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def _require_non_empty_str(payload: dict[str, Any], key: str, label: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ApiError(400, f"Please provide a non-empty {label}.")
    return value.strip()


def _optional_trimmed_str(payload: dict[str, Any], key: str, label: str) -> str | None:
    if key not in payload or payload[key] is None:
        return None
    value = payload[key]
    if not isinstance(value, str) or not value.strip():
        raise ApiError(400, f"{label} must be a non-empty text value when provided.")
    return value.strip()


def _parse_optional_datetime(payload: dict[str, Any], key: str) -> tuple[str | None, int | None]:
    if key not in payload or payload[key] is None:
        return None, None
    try:
        dt = parse_iso_datetime(payload[key], field_name=key)
    except TimestampValidationError as exc:
        raise ApiError(400, str(exc)) from exc
    return format_utc(dt), to_epoch_us(dt)


def _validate_quantity(value: Any) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ApiError(
            400,
            "Loading Completed requires a numeric quantity greater than 0.",
        )
    if not math.isfinite(value) or value <= 0:
        raise ApiError(
            400,
            "Loading Completed requires a quantity greater than 0.",
        )
    return value


def _sanitize_recorded_by(value: str | None) -> str:
    if not value or not value.strip():
        return "system"
    cleaned = value.strip()
    if len(cleaned) > 100:
        raise ApiError(400, "The X-Recorded-By header must be 100 characters or fewer.")
    return cleaned


def _csv_safe(value: str) -> str:
    if value and value[0] in ("=", "+", "-", "@"):
        return f"'{value}"
    return value


def _compute_request_fingerprint(
    trip_id: int,
    event_code: str,
    occurred_at_us: int,
    attributes: dict[str, Any],
    occurrence_id: str | None,
) -> str:
    canonical = json.dumps(
        {
            "trip_id": trip_id,
            "event_code": event_code,
            "occurred_at_us": occurred_at_us,
            "attributes": attributes,
            "occurrence_id": occurrence_id,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _serialize_catalogue_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "order": row["seq_order"],
        "code": row["code"],
        "name": row["name"],
        "active": bool(row["active"]),
        "in_sequence": bool(row["in_sequence"]),
        "repeatable": bool(row["repeatable"]),
        "requires_agreement": bool(row["requires_agreement"]),
        "required_attribute": row["required_attr"],
    }


def _get_trip_or_404(conn: sqlite3.Connection, trip_id: int) -> sqlite3.Row:
    if trip_id < 1 or trip_id > 9_223_372_036_854_775_807:
        raise ApiError(404, f"Trip {trip_id} was not found. Check the trip ID and try again.")
    row = conn.execute(
        "SELECT id, origin, destination, planned_start, planned_end, status, created_at, closed_at FROM trips WHERE id = ?;",
        (trip_id,),
    ).fetchone()
    if row is None:
        raise ApiError(404, f"Trip {trip_id} was not found. Check the trip ID and try again.")
    return row


class FreightEventService:
    """Service enforcing the freight trip event lifecycle and rules."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def create_trip(self, payload: dict[str, Any]) -> dict[str, Any]:
        origin = _require_non_empty_str(payload, "origin", "origin")
        destination = _require_non_empty_str(payload, "destination", "destination")
        planned_start_iso, planned_start_us = _parse_optional_datetime(payload, "planned_start")
        planned_end_iso, planned_end_us = _parse_optional_datetime(payload, "planned_end")

        if (
            planned_start_us is not None
            and planned_end_us is not None
            and planned_end_us < planned_start_us
        ):
            raise ApiError(400, "Planned end time cannot be earlier than planned start time.")

        created_at = format_utc(now_utc())
        with self.db.transaction() as conn:
            cursor = conn.execute(
                """
                INSERT INTO trips (origin, destination, planned_start, planned_end, status, created_at)
                VALUES (?, ?, ?, ?, 'open', ?);
                """,
                (origin, destination, planned_start_iso, planned_end_iso, created_at),
            )
            trip_id = int(cursor.lastrowid)

        return {"trip_id": trip_id, "status": "open"}

    def get_trip(self, trip_id: int) -> dict[str, Any]:
        with self.db.read() as conn:
            row = _get_trip_or_404(conn, trip_id)
        return {
            "trip_id": int(row["id"]),
            "origin": row["origin"],
            "destination": row["destination"],
            "planned_start": row["planned_start"],
            "planned_end": row["planned_end"],
            "status": row["status"],
            "created_at": row["created_at"],
            "closed_at": row["closed_at"],
        }

    def record_agreement(self, trip_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            delivery_date = parse_iso_date(payload.get("delivery_date"), field_name="delivery_date")
        except TimestampValidationError as exc:
            raise ApiError(400, str(exc)) from exc

        terms = _require_non_empty_str(payload, "terms", "agreement terms")
        recorded_at = format_utc(now_utc())

        with self.db.transaction() as conn:
            trip = _get_trip_or_404(conn, trip_id)
            if trip["status"] == "closed":
                raise ApiError(
                    409,
                    "This trip is closed and its agreement cannot be changed.",
                )

            capacity_locked = conn.execute(
                """
                SELECT 1 FROM events
                WHERE trip_id = ? AND event_code = 'capacity_lock_confirmed'
                LIMIT 1;
                """,
                (trip_id,),
            ).fetchone()
            if capacity_locked is not None:
                raise ApiError(
                    409,
                    "The trip agreement cannot be changed after Capacity Lock Confirmed has been recorded.",
                )

            conn.execute(
                """
                INSERT INTO agreements (trip_id, delivery_date, terms, recorded_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(trip_id) DO UPDATE SET
                    delivery_date = excluded.delivery_date,
                    terms = excluded.terms,
                    recorded_at = excluded.recorded_at;
                """,
                (trip_id, delivery_date, terms, recorded_at),
            )

        return {
            "trip_id": trip_id,
            "delivery_date": delivery_date,
            "terms": terms,
            "recorded_at": recorded_at,
        }

    def record_event(
        self,
        trip_id: int,
        payload: dict[str, Any],
        recorded_by: str | None = None,
    ) -> dict[str, Any]:
        actor = _sanitize_recorded_by(recorded_by)
        event_code = _require_non_empty_str(payload, "event_code", "event_code")

        if "occurred_at" not in payload or payload["occurred_at"] is None:
            raise ApiError(
                400,
                "occurred_at is required. Provide an ISO-8601 timestamp with a timezone offset, such as 2026-12-21T10:30:00+05:30.",
            )
        try:
            occurred_dt = parse_iso_datetime(payload["occurred_at"], field_name="occurred_at")
        except TimestampValidationError as exc:
            raise ApiError(400, str(exc)) from exc

        occurred_at_iso = format_utc(occurred_dt)
        occurred_at_us = to_epoch_us(occurred_dt)

        raw_attributes = payload.get("attributes")
        if raw_attributes is None:
            attributes: dict[str, Any] = {}
        elif not isinstance(raw_attributes, dict):
            raise ApiError(400, "attributes must be a JSON object when provided.")
        else:
            attributes = dict(raw_attributes)

        # Normalize key identifying attributes before computing idempotency fingerprint.
        if "vehicle_no" in attributes and isinstance(attributes["vehicle_no"], str):
            attributes["vehicle_no"] = attributes["vehicle_no"].strip()
        if "gate_register_no" in attributes and isinstance(attributes["gate_register_no"], str):
            attributes["gate_register_no"] = attributes["gate_register_no"].strip()

        occurrence_id = _optional_trimmed_str(payload, "occurrence_id", "occurrence_id")
        request_id = _optional_trimmed_str(payload, "request_id", "request_id")
        fingerprint = _compute_request_fingerprint(
            trip_id=trip_id,
            event_code=event_code,
            occurred_at_us=occurred_at_us,
            attributes=attributes,
            occurrence_id=occurrence_id,
        )

        with self.db.transaction() as conn:
            trip = _get_trip_or_404(conn, trip_id)

            # Rule 6: Idempotent retry check runs BEFORE state/order/uniqueness checks
            # so a retried successful call returns the original result cleanly.
            if request_id is not None:
                existing_req = conn.execute(
                    """
                    SELECT id, recorded_at, request_fingerprint
                    FROM events
                    WHERE request_id = ?;
                    """,
                    (request_id,),
                ).fetchone()
                if existing_req is not None:
                    if existing_req["request_fingerprint"] == fingerprint:
                        return {
                            "event_id": int(existing_req["id"]),
                            "recorded_at": existing_req["recorded_at"],
                        }
                    raise ApiError(
                        409,
                        "This request_id has already been used for a different event. Send a new request_id.",
                    )

            if trip["status"] == "closed":
                raise ApiError(
                    409,
                    "This trip is closed and cannot accept new events.",
                )

            cat_row = conn.execute(
                """
                SELECT seq_order, code, name, active, in_sequence, repeatable, requires_agreement, required_attr
                FROM catalogue
                WHERE code = ?;
                """,
                (event_code,),
            ).fetchone()
            if cat_row is None:
                raise ApiError(
                    400,
                    "That event_code is not recognized. Call GET /catalogue to see the valid event codes.",
                )

            # Rule 3 (future check): reject timestamps beyond 2-minute clock skew.
            current_utc = now_utc()
            if occurred_dt > current_utc + timedelta(seconds=CLOCK_SKEW_SECONDS):
                raise ApiError(
                    400,
                    "occurred_at cannot be in the future (up to 2 minutes of clock skew is allowed). Check the timestamp and try again.",
                )

            # Rule 7: Deactivated events cannot be recorded.
            if not cat_row["active"]:
                raise ApiError(
                    409,
                    f"{cat_row['name']} is currently inactive and cannot be recorded.",
                )

            # Rule 1: Every earlier event in the fixed sequence must be recorded first.
            earlier_missing = conn.execute(
                """
                SELECT c.name
                FROM catalogue c
                WHERE c.in_sequence = 1
                  AND c.seq_order < ?
                  AND NOT EXISTS (
                      SELECT 1 FROM events e
                      WHERE e.trip_id = ? AND e.event_code = c.code
                  )
                ORDER BY c.seq_order ASC
                LIMIT 1;
                """,
                (cat_row["seq_order"], trip_id),
            ).fetchone()
            if earlier_missing is not None:
                raise ApiError(
                    409,
                    f"{earlier_missing['name']} has to be recorded first.",
                )

            # Rule 2: Once-only for events 1-6; repeatable with new occurrence_id for loading_completed.
            if cat_row["repeatable"]:
                if occurrence_id is None:
                    raise ApiError(
                        400,
                        f"{cat_row['name']} requires a non-empty occurrence_id for each load.",
                    )
                dup_occ = conn.execute(
                    """
                    SELECT 1 FROM events
                    WHERE trip_id = ? AND event_code = ? AND occurrence_id = ?
                    LIMIT 1;
                    """,
                    (trip_id, event_code, occurrence_id),
                ).fetchone()
                if dup_occ is not None:
                    raise ApiError(
                        409,
                        f"That occurrence_id has already been used for {cat_row['name']} on this trip. Provide a new occurrence_id.",
                    )
            else:
                already_recorded = conn.execute(
                    """
                    SELECT 1 FROM events
                    WHERE trip_id = ? AND event_code = ?
                    LIMIT 1;
                    """,
                    (trip_id, event_code),
                ).fetchone()
                if already_recorded is not None:
                    raise ApiError(
                        409,
                        f"{cat_row['name']} has already been recorded for this trip and cannot be recorded again.",
                    )

            # Rule 5: Trip agreement required before capacity_lock_confirmed.
            if cat_row["requires_agreement"]:
                agreement = conn.execute(
                    "SELECT 1 FROM agreements WHERE trip_id = ? LIMIT 1;",
                    (trip_id,),
                ).fetchone()
                if agreement is None:
                    raise ApiError(
                        409,
                        f"A trip agreement must be recorded before {cat_row['name']} can be added. Record the agreement first.",
                    )

            # Rule 3 (monotonic order): must not be earlier than the previous event's occurred_at.
            latest_event = conn.execute(
                """
                SELECT e.occurred_at, e.occurred_at_us, c.name
                FROM events e
                JOIN catalogue c ON c.code = e.event_code
                WHERE e.trip_id = ?
                ORDER BY e.occurred_at_us DESC, e.id DESC
                LIMIT 1;
                """,
                (trip_id,),
            ).fetchone()
            if latest_event is not None and occurred_at_us < latest_event["occurred_at_us"]:
                raise ApiError(
                    409,
                    f"occurred_at cannot be earlier than the previous event ({latest_event['name']} at {latest_event['occurred_at']}). Equal times are allowed.",
                )

            # Rule 4: Required attributes per catalogue.
            gate_register_no: str | None = None
            required_attr = cat_row["required_attr"]
            if required_attr == "vehicle_no":
                vehicle_no = attributes.get("vehicle_no")
                if not isinstance(vehicle_no, str) or not vehicle_no.strip():
                    raise ApiError(
                        400,
                        f"{cat_row['name']} requires a non-empty vehicle_no attribute.",
                    )
                attributes["vehicle_no"] = vehicle_no.strip()
            elif required_attr == "gate_register_no":
                gate_val = attributes.get("gate_register_no")
                if not isinstance(gate_val, str) or not gate_val.strip():
                    raise ApiError(
                        400,
                        f"{cat_row['name']} requires a non-empty gate_register_no attribute.",
                    )
                gate_register_no = gate_val.strip()
                attributes["gate_register_no"] = gate_register_no
                dup_gate = conn.execute(
                    """
                    SELECT trip_id FROM events
                    WHERE gate_register_no = ? COLLATE NOCASE
                    LIMIT 1;
                    """,
                    (gate_register_no,),
                ).fetchone()
                if dup_gate is not None:
                    raise ApiError(
                        409,
                        "That gate_register_no has already been used on another trip. Provide a unique gate_register_no.",
                    )
            elif required_attr == "quantity":
                attributes["quantity"] = _validate_quantity(attributes.get("quantity"))

            recorded_at_iso = format_utc(current_utc)
            try:
                cursor = conn.execute(
                    """
                    INSERT INTO events (
                        trip_id, event_code, seq_order, occurred_at, occurred_at_us,
                        recorded_at, recorded_by, attributes, occurrence_id,
                        gate_register_no, request_id, request_fingerprint
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        trip_id,
                        event_code,
                        cat_row["seq_order"],
                        occurred_at_iso,
                        occurred_at_us,
                        recorded_at_iso,
                        actor,
                        json.dumps(attributes, separators=(",", ":")),
                        occurrence_id,
                        gate_register_no,
                        request_id,
                        fingerprint,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ApiError(
                    409,
                    "This event conflicts with an existing record. Refresh the trip events and try again.",
                ) from exc

            event_id = int(cursor.lastrowid)

        return {"event_id": event_id, "recorded_at": recorded_at_iso}

    def list_events(self, trip_id: int) -> list[dict[str, Any]]:
        with self.db.read() as conn:
            _get_trip_or_404(conn, trip_id)
            rows = conn.execute(
                """
                SELECT e.id, e.seq_order, e.event_code, c.name, e.occurred_at,
                       e.recorded_at, e.recorded_by, e.attributes,
                       e.occurrence_id, e.request_id
                FROM events e
                JOIN catalogue c ON c.code = e.event_code
                WHERE e.trip_id = ?
                ORDER BY e.seq_order ASC, e.id ASC;
                """,
                (trip_id,),
            ).fetchall()

        return [
            {
                "event_id": int(row["id"]),
                "seq_order": int(row["seq_order"]),
                "event_code": row["event_code"],
                "name": row["name"],
                "occurred_at": row["occurred_at"],
                "recorded_at": row["recorded_at"],
                "recorded_by": row["recorded_by"],
                "attributes": json.loads(row["attributes"]),
                "occurrence_id": row["occurrence_id"],
                "request_id": row["request_id"],
            }
            for row in rows
        ]

    def get_next_event(self, trip_id: int) -> dict[str, Any]:
        with self.db.read() as conn:
            trip = _get_trip_or_404(conn, trip_id)
            if trip["status"] == "closed":
                return {"next": None}

            row = conn.execute(
                """
                SELECT c.code, c.name
                FROM catalogue c
                WHERE c.in_sequence = 1
                  AND NOT EXISTS (
                      SELECT 1 FROM events e
                      WHERE e.trip_id = ? AND e.event_code = c.code
                  )
                ORDER BY c.seq_order ASC
                LIMIT 1;
                """,
                (trip_id,),
            ).fetchone()

        if row is None:
            return {"next": None}
        return {"next": {"code": row["code"], "name": row["name"]}}

    def build_timeline_csv(self, trip_id: int) -> str:
        events = self.list_events(trip_id)
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\r\n")
        writer.writerow(["#", "Event", "Occurred At", "Recorded At", "Recorded By"])
        for index, event in enumerate(events, start=1):
            writer.writerow(
                [
                    index,
                    event["name"],
                    format_ist_csv(event["occurred_at"]),
                    format_ist_csv(event["recorded_at"]),
                    _csv_safe(event["recorded_by"]),
                ]
            )
        return buffer.getvalue()

    def close_trip(self, trip_id: int) -> dict[str, Any]:
        with self.db.transaction() as conn:
            trip = _get_trip_or_404(conn, trip_id)
            if trip["status"] == "closed":
                raise ApiError(409, "This trip is already closed.")

            missing_rows = conn.execute(
                """
                SELECT c.name
                FROM catalogue c
                WHERE c.in_sequence = 1
                  AND NOT EXISTS (
                      SELECT 1 FROM events e
                      WHERE e.trip_id = ? AND e.event_code = c.code
                  )
                ORDER BY c.seq_order ASC;
                """,
                (trip_id,),
            ).fetchall()

            if missing_rows:
                names = [row["name"] for row in missing_rows]
                label = "event" if len(names) == 1 else "events"
                raise ApiError(
                    409,
                    f"Cannot close this trip yet. Missing {label}: {', '.join(names)}.",
                )

            closed_at = format_utc(now_utc())
            conn.execute(
                "UPDATE trips SET status = 'closed', closed_at = ? WHERE id = ?;",
                (closed_at, trip_id),
            )

        return {"trip_id": trip_id, "status": "closed", "closed_at": closed_at}

    def list_catalogue(self) -> list[dict[str, Any]]:
        with self.db.read() as conn:
            rows = conn.execute(
                """
                SELECT seq_order, code, name, active, in_sequence, repeatable, requires_agreement, required_attr
                FROM catalogue
                ORDER BY seq_order ASC;
                """
            ).fetchall()
        return [_serialize_catalogue_row(row) for row in rows]

    def update_catalogue_item(self, code: str, payload: dict[str, Any]) -> dict[str, Any]:
        has_name = "name" in payload
        has_active = "active" in payload
        if not has_name and not has_active:
            raise ApiError(
                400,
                "Provide at least one field to update: name or active.",
            )

        new_name: str | None = None
        if has_name:
            val = payload["name"]
            if not isinstance(val, str) or not val.strip():
                raise ApiError(400, "Event name must be a non-empty text value.")
            new_name = val.strip()

        new_active: bool | None = None
        if has_active:
            val = payload["active"]
            if not isinstance(val, bool):
                raise ApiError(400, "active must be either true or false.")
            new_active = val

        with self.db.transaction() as conn:
            row = conn.execute(
                """
                SELECT seq_order, code, name, active, in_sequence, repeatable, requires_agreement, required_attr
                FROM catalogue
                WHERE code = ?;
                """,
                (code,),
            ).fetchone()
            if row is None:
                raise ApiError(
                    404,
                    "That catalogue event was not found. Call GET /catalogue to see the valid event codes.",
                )

            if new_active is False and row["in_sequence"]:
                raise ApiError(
                    409,
                    f"{row['name']} cannot be deactivated while it is part of the fixed sequence.",
                )

            updated_name = new_name if new_name is not None else row["name"]
            updated_active = int(new_active) if new_active is not None else row["active"]

            conn.execute(
                "UPDATE catalogue SET name = ?, active = ? WHERE code = ?;",
                (updated_name, updated_active, code),
            )

            updated = conn.execute(
                """
                SELECT seq_order, code, name, active, in_sequence, repeatable, requires_agreement, required_attr
                FROM catalogue
                WHERE code = ?;
                """,
                (code,),
            ).fetchone()

        return _serialize_catalogue_row(updated)
