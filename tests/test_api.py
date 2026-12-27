"""End-to-end API and rule enforcement tests."""

from __future__ import annotations

import csv
import io
import os
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app.main import create_app
from app.time_utils import format_ist_csv, format_utc

IST = timezone(timedelta(hours=5, minutes=30))


def _ts(offset_seconds: int = 0) -> str:
    """Build an ISO-8601 UTC timestamp relative to current time."""
    dt = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=offset_seconds)
    return format_utc(dt)


class FreightTripEventsTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmpdir.name, "test_freight.db")
        self.app = create_app(self.db_path)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.client.close()
        self._tmpdir.cleanup()

    def create_trip(
        self,
        origin: str = "Mumbai",
        destination: str = "Bengaluru",
        **extra: object,
    ) -> int:
        resp = self.client.post(
            "/trips",
            json={"origin": origin, "destination": destination, **extra},
        )
        self.assertEqual(resp.status_code, 201, resp.text)
        body = resp.json()
        self.assertEqual(body["status"], "open")
        self.assertIsInstance(body["trip_id"], int)
        return body["trip_id"]

    def add_agreement(
        self,
        trip_id: int,
        delivery_date: str = "2026-12-30",
        terms: str = "Net 30 freight terms",
    ) -> None:
        resp = self.client.post(
            f"/trips/{trip_id}/agreement",
            json={"delivery_date": delivery_date, "terms": terms},
        )
        self.assertEqual(resp.status_code, 200, resp.text)

    def advance_to_step(
        self,
        trip_id: int,
        last_step: int,
        base_offset: int = -600,
        gate_register_no: str | None = None,
        with_agreement: bool = True,
    ) -> list[dict]:
        """Record events sequentially from step 1 up to last_step (inclusive)."""
        gate_no = gate_register_no or f"GR-{trip_id}-001"
        specs = [
            ("demand_entry_recorded", {}, None),
            ("shipment_id_generated", {}, None),
            ("carrier_selected", {}, None),
            ("capacity_lock_confirmed", {}, None),
            ("vehicle_assigned", {"vehicle_no": "MH-12-AB-1234"}, None),
            ("gate_entry_recorded", {"gate_register_no": gate_no}, None),
            ("loading_completed", {"quantity": 18.5}, "load-1"),
        ]
        results: list[dict] = []
        for idx in range(last_step):
            code, attrs, occ = specs[idx]
            if code == "capacity_lock_confirmed" and with_agreement:
                self.add_agreement(trip_id)
            payload: dict[str, object] = {
                "event_code": code,
                "occurred_at": _ts(base_offset + idx * 10),
            }
            if attrs:
                payload["attributes"] = attrs
            if occ is not None:
                payload["occurrence_id"] = occ
            resp = self.client.post(f"/trips/{trip_id}/events", json=payload)
            self.assertEqual(resp.status_code, 201, f"step {idx + 1} failed: {resp.text}")
            results.append(resp.json())
        return results

    def assert_error(self, resp, expected_status: int) -> str:
        self.assertEqual(resp.status_code, expected_status, resp.text)
        body = resp.json()
        self.assertEqual(set(body.keys()), {"error"})
        self.assertIsInstance(body["error"], str)
        self.assertTrue(body["error"].strip())
        self.assertNotIn("Traceback", body["error"])
        return body["error"]


class TestTripsAndLifecycle(FreightTripEventsTestBase):
    def test_health_endpoint(self) -> None:
        resp = self.client.get("/health")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"status": "ok"})

    def test_demo_ui_served_at_root(self) -> None:
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/html", resp.headers["content-type"])
        self.assertIn("Freight Trip Events", resp.text)

    def test_create_trip_with_optional_dates(self) -> None:
        trip_id = self.create_trip(
            origin="Pune",
            destination="Delhi",
            planned_start="2026-12-26T08:00:00+05:30",
            planned_end="2026-12-28T20:00:00+05:30",
        )
        self.assertGreater(trip_id, 0)

    def test_create_trip_rejects_invalid_inputs(self) -> None:
        self.assert_error(self.client.post("/trips", json={"origin": "", "destination": "Delhi"}), 400)
        self.assert_error(self.client.post("/trips", json={"origin": "Pune"}), 400)
        self.assert_error(
            self.client.post(
                "/trips",
                json={
                    "origin": "Pune",
                    "destination": "Delhi",
                    "planned_start": "2026-12-28T10:00:00Z",
                    "planned_end": "2026-12-27T10:00:00Z",
                },
            ),
            400,
        )
        self.assert_error(
            self.client.post(
                "/trips",
                json={
                    "origin": "Pune",
                    "destination": "Delhi",
                    "planned_start": "2026-12-28T10:00:00",
                },
            ),
            400,
        )

    def test_full_happy_path_lifecycle(self) -> None:
        trip_id = self.create_trip()

        nxt = self.client.get(f"/trips/{trip_id}/next-event")
        self.assertEqual(nxt.status_code, 200)
        self.assertEqual(
            nxt.json(),
            {"next": {"code": "demand_entry_recorded", "name": "Demand Entry Recorded"}},
        )

        self.advance_to_step(trip_id, last_step=6, base_offset=-600, gate_register_no="GR-HAPPY-01")
        nxt = self.client.get(f"/trips/{trip_id}/next-event")
        self.assertEqual(
            nxt.json(),
            {"next": {"code": "loading_completed", "name": "Loading Completed"}},
        )

        # Record two loading_completed events with distinct occurrence_ids.
        first_load = self.client.post(
            f"/trips/{trip_id}/events",
            json={
                "event_code": "loading_completed",
                "occurred_at": _ts(-100),
                "attributes": {"quantity": 10},
                "occurrence_id": "load-a",
                "request_id": "req-load-a",
            },
            headers={"X-Recorded-By": "Warehouse Clerk"},
        )
        self.assertEqual(first_load.status_code, 201, first_load.text)

        second_load = self.client.post(
            f"/trips/{trip_id}/events",
            json={
                "event_code": "loading_completed",
                "occurred_at": _ts(-90),
                "attributes": {"quantity": 7.5},
                "occurrence_id": "load-b",
                "request_id": "req-load-b",
            },
            headers={"X-Recorded-By": "Supervisor"},
        )
        self.assertEqual(second_load.status_code, 201, second_load.text)

        nxt = self.client.get(f"/trips/{trip_id}/next-event")
        self.assertEqual(nxt.json(), {"next": None})

        events_resp = self.client.get(f"/trips/{trip_id}/events")
        self.assertEqual(events_resp.status_code, 200)
        events = events_resp.json()
        self.assertEqual(len(events), 8)
        for ev in events:
            self.assertTrue(ev["occurred_at"].endswith("Z"))
            self.assertTrue(ev["recorded_at"].endswith("Z"))

        close_resp = self.client.post(f"/trips/{trip_id}/close")
        self.assertEqual(close_resp.status_code, 200, close_resp.text)
        self.assertEqual(close_resp.json()["status"], "closed")

        trip_status = self.client.get(f"/trips/{trip_id}")
        self.assertEqual(trip_status.status_code, 200)
        self.assertEqual(trip_status.json()["status"], "closed")
        self.assertIsNotNone(trip_status.json()["closed_at"])

        nxt = self.client.get(f"/trips/{trip_id}/next-event")
        self.assertEqual(nxt.json(), {"next": None})

    def test_persistence_across_app_restart(self) -> None:
        trip_id = self.create_trip()
        self.advance_to_step(trip_id, last_step=6, gate_register_no="GR-PERSIST-01")
        self.client.close()

        restarted_app = create_app(self.db_path)
        with TestClient(restarted_app) as restarted_client:
            events_resp = restarted_client.get(f"/trips/{trip_id}/events")
            self.assertEqual(events_resp.status_code, 200)
            self.assertEqual(len(events_resp.json()), 6)

            trip_2 = restarted_client.post(
                "/trips",
                json={"origin": "Chennai", "destination": "Hyderabad"},
            ).json()["trip_id"]
            # Gate register uniqueness still holds across restart.
            self._advance_via(restarted_client, trip_2, gate_no="GR-PERSIST-01")

    def _advance_via(self, client: TestClient, trip_id: int, gate_no: str) -> None:
        client.post(f"/trips/{trip_id}/agreement", json={"delivery_date": "2026-12-30", "terms": "Standard"})
        steps = [
            ("demand_entry_recorded", {}),
            ("shipment_id_generated", {}),
            ("carrier_selected", {}),
            ("capacity_lock_confirmed", {}),
            ("vehicle_assigned", {"vehicle_no": "TN-01-XY-9999"}),
        ]
        for idx, (code, attrs) in enumerate(steps):
            resp = client.post(
                f"/trips/{trip_id}/events",
                json={"event_code": code, "occurred_at": _ts(-300 + idx * 5), "attributes": attrs},
            )
            self.assertEqual(resp.status_code, 201, resp.text)

        dup = client.post(
            f"/trips/{trip_id}/events",
            json={
                "event_code": "gate_entry_recorded",
                "occurred_at": _ts(-100),
                "attributes": {"gate_register_no": gate_no},
            },
        )
        self.assert_error(dup, 409)


class TestOrderAndUniquenessRules(FreightTripEventsTestBase):
    def test_rule_1_order_enforced_matches_example_message(self) -> None:
        trip_id = self.create_trip()
        resp = self.client.post(
            f"/trips/{trip_id}/events",
            json={
                "event_code": "shipment_id_generated",
                "occurred_at": _ts(-60),
                "request_id": "r-1001",
            },
        )
        msg = self.assert_error(resp, 409)
        self.assertEqual(msg, "Demand Entry Recorded has to be recorded first.")

    def test_rule_1_skipping_middle_event_rejected_even_without_required_attr(self) -> None:
        trip_id = self.create_trip()
        self.advance_to_step(trip_id, last_step=2)
        resp = self.client.post(
            f"/trips/{trip_id}/events",
            json={"event_code": "vehicle_assigned", "occurred_at": _ts(-60)},
        )
        msg = self.assert_error(resp, 409)
        self.assertEqual(msg, "Carrier Selected has to be recorded first.")

    def test_rule_2_once_only_for_events_1_to_6(self) -> None:
        trip_id = self.create_trip()
        self.advance_to_step(trip_id, last_step=1)
        dup = self.client.post(
            f"/trips/{trip_id}/events",
            json={
                "event_code": "demand_entry_recorded",
                "occurred_at": _ts(-50),
                "request_id": "different-req-id",
            },
        )
        self.assert_error(dup, 409)

    def test_rule_2_loading_completed_requires_new_occurrence_id(self) -> None:
        trip_id = self.create_trip()
        self.advance_to_step(trip_id, last_step=6)

        missing_occ = self.client.post(
            f"/trips/{trip_id}/events",
            json={
                "event_code": "loading_completed",
                "occurred_at": _ts(-50),
                "attributes": {"quantity": 5},
            },
        )
        self.assert_error(missing_occ, 400)

        first = self.client.post(
            f"/trips/{trip_id}/events",
            json={
                "event_code": "loading_completed",
                "occurred_at": _ts(-50),
                "attributes": {"quantity": 5},
                "occurrence_id": "occ-1",
            },
        )
        self.assertEqual(first.status_code, 201, first.text)

        dup_occ = self.client.post(
            f"/trips/{trip_id}/events",
            json={
                "event_code": "loading_completed",
                "occurred_at": _ts(-40),
                "attributes": {"quantity": 3},
                "occurrence_id": "occ-1",
            },
        )
        self.assert_error(dup_occ, 409)

        new_occ = self.client.post(
            f"/trips/{trip_id}/events",
            json={
                "event_code": "loading_completed",
                "occurred_at": _ts(-40),
                "attributes": {"quantity": 3},
                "occurrence_id": "occ-2",
            },
        )
        self.assertEqual(new_occ.status_code, 201, new_occ.text)


class TestTimeRules(FreightTripEventsTestBase):
    def test_rule_3_requires_valid_timezone_aware_occurred_at(self) -> None:
        trip_id = self.create_trip()
        for bad_value in [None, "", "2026-12-21", "2026-12-21T10:30:00", "not-a-date"]:
            resp = self.client.post(
                f"/trips/{trip_id}/events",
                json={"event_code": "demand_entry_recorded", "occurred_at": bad_value},
            )
            self.assert_error(resp, 400)

    def test_rule_3_future_rejected_beyond_2_minute_clock_skew(self) -> None:
        trip_id = self.create_trip()
        too_future = self.client.post(
            f"/trips/{trip_id}/events",
            json={"event_code": "demand_entry_recorded", "occurred_at": _ts(180)},
        )
        self.assert_error(too_future, 400)

        within_skew = self.client.post(
            f"/trips/{trip_id}/events",
            json={"event_code": "demand_entry_recorded", "occurred_at": _ts(90)},
        )
        self.assertEqual(within_skew.status_code, 201, within_skew.text)

    def test_rule_3_not_earlier_than_previous_but_equal_allowed(self) -> None:
        trip_id = self.create_trip()
        t0 = _ts(-300)
        t_earlier = _ts(-310)
        t_later = _ts(-290)

        r1 = self.client.post(
            f"/trips/{trip_id}/events",
            json={"event_code": "demand_entry_recorded", "occurred_at": t0},
        )
        self.assertEqual(r1.status_code, 201)

        r_bad = self.client.post(
            f"/trips/{trip_id}/events",
            json={"event_code": "shipment_id_generated", "occurred_at": t_earlier},
        )
        self.assert_error(r_bad, 409)

        # Equal timestamp is allowed.
        r_equal = self.client.post(
            f"/trips/{trip_id}/events",
            json={"event_code": "shipment_id_generated", "occurred_at": t0},
        )
        self.assertEqual(r_equal.status_code, 201, r_equal.text)

        # Later timestamp also allowed.
        r_later = self.client.post(
            f"/trips/{trip_id}/events",
            json={"event_code": "carrier_selected", "occurred_at": t_later},
        )
        self.assertEqual(r_later.status_code, 201, r_later.text)


class TestAttributesAndAgreementRules(FreightTripEventsTestBase):
    def test_rule_4_vehicle_no_required(self) -> None:
        trip_id = self.create_trip()
        self.advance_to_step(trip_id, last_step=4)

        for attrs in [{}, {"vehicle_no": ""}, {"vehicle_no": "   "}, {"vehicle_no": 1234}]:
            resp = self.client.post(
                f"/trips/{trip_id}/events",
                json={
                    "event_code": "vehicle_assigned",
                    "occurred_at": _ts(-100),
                    "attributes": attrs,
                },
            )
            self.assert_error(resp, 400)

        ok = self.client.post(
            f"/trips/{trip_id}/events",
            json={
                "event_code": "vehicle_assigned",
                "occurred_at": _ts(-100),
                "attributes": {"vehicle_no": "  KA-01-HH-4321  "},
            },
        )
        self.assertEqual(ok.status_code, 201, ok.text)
        events = self.client.get(f"/trips/{trip_id}/events").json()
        self.assertEqual(events[-1]["attributes"]["vehicle_no"], "KA-01-HH-4321")

    def test_rule_4_gate_register_no_required_and_globally_unique_case_insensitive(self) -> None:
        trip_1 = self.create_trip()
        self.advance_to_step(trip_1, last_step=5)

        for attrs in [{}, {"gate_register_no": ""}, {"gate_register_no": "   "}]:
            resp = self.client.post(
                f"/trips/{trip_1}/events",
                json={
                    "event_code": "gate_entry_recorded",
                    "occurred_at": _ts(-90),
                    "attributes": attrs,
                },
            )
            self.assert_error(resp, 400)

        ok = self.client.post(
            f"/trips/{trip_1}/events",
            json={
                "event_code": "gate_entry_recorded",
                "occurred_at": _ts(-90),
                "attributes": {"gate_register_no": "GATE-2026-009"},
            },
        )
        self.assertEqual(ok.status_code, 201)

        trip_2 = self.create_trip(origin="Surat", destination="Jaipur")
        self.advance_to_step(trip_2, last_step=5)
        dup = self.client.post(
            f"/trips/{trip_2}/events",
            json={
                "event_code": "gate_entry_recorded",
                "occurred_at": _ts(-80),
                "attributes": {"gate_register_no": " gate-2026-009 "},
            },
        )
        self.assert_error(dup, 409)

    def test_rule_4_loading_quantity_validation(self) -> None:
        trip_id = self.create_trip()
        self.advance_to_step(trip_id, last_step=6)

        for bad_attrs in [
            {},
            {"quantity": 0},
            {"quantity": -4.5},
            {"quantity": "10"},
            {"quantity": True},
            {"quantity": None},
        ]:
            resp = self.client.post(
                f"/trips/{trip_id}/events",
                json={
                    "event_code": "loading_completed",
                    "occurred_at": _ts(-50),
                    "attributes": bad_attrs,
                    "occurrence_id": "occ-bad",
                },
            )
            self.assert_error(resp, 400)

        # Raw JSON NaN must also return clean 400 {"error": "..."}.
        nan_resp = self.client.post(
            f"/trips/{trip_id}/events",
            content='{"event_code":"loading_completed","occurred_at":"'
            + _ts(-50)
            + '","attributes":{"quantity":NaN},"occurrence_id":"occ-nan"}',
            headers={"Content-Type": "application/json"},
        )
        self.assert_error(nan_resp, 400)

        ok = self.client.post(
            f"/trips/{trip_id}/events",
            json={
                "event_code": "loading_completed",
                "occurred_at": _ts(-50),
                "attributes": {"quantity": 0.25},
                "occurrence_id": "occ-small",
            },
        )
        self.assertEqual(ok.status_code, 201, ok.text)

    def test_rule_5_agreement_required_and_locked_after_capacity_lock(self) -> None:
        trip_id = self.create_trip()
        self.advance_to_step(trip_id, last_step=3)

        blocked = self.client.post(
            f"/trips/{trip_id}/events",
            json={"event_code": "capacity_lock_confirmed", "occurred_at": _ts(-100)},
        )
        self.assert_error(blocked, 409)

        # Invalid agreement payloads fail cleanly with 400.
        self.assert_error(
            self.client.post(
                f"/trips/{trip_id}/agreement",
                json={"delivery_date": "2026-99-99", "terms": "Net 30"},
            ),
            400,
        )
        self.assert_error(
            self.client.post(
                f"/trips/{trip_id}/agreement",
                json={"delivery_date": "2026-12-30", "terms": "  "},
            ),
            400,
        )

        self.add_agreement(trip_id, delivery_date="2026-12-29", terms="Draft terms")
        # Agreement may be updated before capacity_lock_confirmed.
        self.add_agreement(trip_id, delivery_date="2026-12-31", terms="Final terms")

        ok = self.client.post(
            f"/trips/{trip_id}/events",
            json={"event_code": "capacity_lock_confirmed", "occurred_at": _ts(-90)},
        )
        self.assertEqual(ok.status_code, 201, ok.text)

        # Once capacity is locked, changing the agreement is refused.
        locked = self.client.post(
            f"/trips/{trip_id}/agreement",
            json={"delivery_date": "2027-01-05", "terms": "Tampered"},
        )
        self.assert_error(locked, 409)


class TestRetryRule(FreightTripEventsTestBase):
    def test_rule_6_idempotent_retry_returns_first_result_and_avoids_duplicate(self) -> None:
        trip_id = self.create_trip()
        t_utc = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=5)
        t_ist = t_utc.astimezone(IST)

        first = self.client.post(
            f"/trips/{trip_id}/events",
            json={
                "event_code": "demand_entry_recorded",
                "occurred_at": t_ist.isoformat(),
                "request_id": "req-idem-1",
            },
        )
        self.assertEqual(first.status_code, 201, first.text)

        # Retry with the exact same instant expressed in UTC Z.
        second = self.client.post(
            f"/trips/{trip_id}/events",
            json={
                "event_code": "demand_entry_recorded",
                "occurred_at": format_utc(t_utc),
                "request_id": "req-idem-1",
            },
        )
        self.assertEqual(second.status_code, 201, second.text)
        self.assertEqual(second.json(), first.json())

        events = self.client.get(f"/trips/{trip_id}/events").json()
        self.assertEqual(len(events), 1)

    def test_rule_6_retry_works_for_gate_entry_loading_and_after_close(self) -> None:
        trip_id = self.create_trip()
        self.advance_to_step(trip_id, last_step=5)

        gate_payload = {
            "event_code": "gate_entry_recorded",
            "occurred_at": _ts(-100),
            "attributes": {"gate_register_no": "GR-RETRY-01"},
            "request_id": "req-gate-retry",
        }
        g1 = self.client.post(f"/trips/{trip_id}/events", json=gate_payload)
        g2 = self.client.post(f"/trips/{trip_id}/events", json=gate_payload)
        self.assertEqual(g1.status_code, 201)
        self.assertEqual(g2.status_code, 201)
        self.assertEqual(g1.json(), g2.json())

        load_payload = {
            "event_code": "loading_completed",
            "occurred_at": _ts(-50),
            "attributes": {"quantity": 12},
            "occurrence_id": "load-retry-1",
            "request_id": "req-load-retry",
        }
        l1 = self.client.post(f"/trips/{trip_id}/events", json=load_payload)
        self.assertEqual(l1.status_code, 201)

        self.assertEqual(self.client.post(f"/trips/{trip_id}/close").status_code, 200)

        # Retrying the final loading event even after trip close returns original 201 result.
        l2 = self.client.post(f"/trips/{trip_id}/events", json=load_payload)
        self.assertEqual(l2.status_code, 201, l2.text)
        self.assertEqual(l2.json(), l1.json())

    def test_rule_6_reusing_request_id_for_different_payload_returns_409(self) -> None:
        trip_1 = self.create_trip()
        trip_2 = self.create_trip()
        payload = {
            "event_code": "demand_entry_recorded",
            "occurred_at": _ts(-100),
            "request_id": "shared-req-id",
        }
        self.assertEqual(self.client.post(f"/trips/{trip_1}/events", json=payload).status_code, 201)

        conflict = self.client.post(f"/trips/{trip_2}/events", json=payload)
        self.assert_error(conflict, 409)


class TestCatalogueRules(FreightTripEventsTestBase):
    def test_rule_7_list_edit_name_and_prevent_deactivation(self) -> None:
        cat = self.client.get("/catalogue")
        self.assertEqual(cat.status_code, 200)
        items = cat.json()
        self.assertEqual(len(items), 7)
        self.assertEqual([item["order"] for item in items], [1, 2, 3, 4, 5, 6, 7])

        # Edit name of event 1.
        updated = self.client.put(
            "/catalogue/demand_entry_recorded",
            json={"name": "Demand Logged"},
        )
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json()["name"], "Demand Logged")

        # Updated name is reflected in next-event, error messages, and CSV.
        trip_id = self.create_trip()
        self.assertEqual(
            self.client.get(f"/trips/{trip_id}/next-event").json()["next"]["name"],
            "Demand Logged",
        )
        out_of_order = self.client.post(
            f"/trips/{trip_id}/events",
            json={"event_code": "shipment_id_generated", "occurred_at": _ts(-60)},
        )
        self.assertEqual(self.assert_error(out_of_order, 409), "Demand Logged has to be recorded first.")

        # Cannot deactivate any event in the fixed sequence.
        deactivate = self.client.put(
            "/catalogue/carrier_selected",
            json={"active": False},
        )
        self.assert_error(deactivate, 409)

        # Validation failures.
        self.assert_error(self.client.put("/catalogue/nonexistent_code", json={"name": "X"}), 404)
        self.assert_error(self.client.put("/catalogue/carrier_selected", json={}), 400)
        self.assert_error(self.client.put("/catalogue/carrier_selected", json={"name": "   "}), 400)
        self.assert_error(self.client.put("/catalogue/carrier_selected", json={"active": "no"}), 400)

    def test_rule_7_deactivated_event_cannot_be_recorded(self) -> None:
        trip_id = self.create_trip()
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("UPDATE catalogue SET active = 0 WHERE code = 'demand_entry_recorded';")
            conn.commit()
        finally:
            conn.close()

        resp = self.client.post(
            f"/trips/{trip_id}/events",
            json={"event_code": "demand_entry_recorded", "occurred_at": _ts(-60)},
        )
        msg = self.assert_error(resp, 409)
        self.assertIn("inactive", msg.lower())


class TestCloseCsvAndErrorFormatting(FreightTripEventsTestBase):
    def test_rule_8_close_lists_missing_events_and_locks_trip(self) -> None:
        trip_id = self.create_trip()
        empty_close = self.client.post(f"/trips/{trip_id}/close")
        msg = self.assert_error(empty_close, 409)
        for expected in [
            "Demand Entry Recorded",
            "Shipment ID Generated",
            "Carrier Selected",
            "Capacity Lock Confirmed",
            "Vehicle Assigned",
            "Gate Entry Recorded",
            "Loading Completed",
        ]:
            self.assertIn(expected, msg)

        self.advance_to_step(trip_id, last_step=6)
        partial_close = self.client.post(f"/trips/{trip_id}/close")
        msg_partial = self.assert_error(partial_close, 409)
        self.assertIn("Loading Completed", msg_partial)
        self.assertNotIn("Demand Entry Recorded", msg_partial)

        ok_load = self.client.post(
            f"/trips/{trip_id}/events",
            json={
                "event_code": "loading_completed",
                "occurred_at": _ts(-40),
                "attributes": {"quantity": 10},
                "occurrence_id": "final-load",
            },
        )
        self.assertEqual(ok_load.status_code, 201)

        closed = self.client.post(f"/trips/{trip_id}/close")
        self.assertEqual(closed.status_code, 200)
        self.assertEqual(closed.json()["status"], "closed")

        self.assert_error(self.client.post(f"/trips/{trip_id}/close"), 409)
        self.assert_error(
            self.client.post(
                f"/trips/{trip_id}/events",
                json={
                    "event_code": "loading_completed",
                    "occurred_at": _ts(-20),
                    "attributes": {"quantity": 5},
                    "occurrence_id": "after-close-load",
                },
            ),
            409,
        )
        self.assert_error(
            self.client.post(
                f"/trips/{trip_id}/agreement",
                json={"delivery_date": "2027-01-01", "terms": "Late change"},
            ),
            409,
        )

    def test_rule_9_csv_format_ist_conversion_and_utc_storage(self) -> None:
        # Exact format check matching the assignment PDF example.
        self.assertEqual(format_ist_csv("2026-12-21T11:26:00Z"), "21 Dec 2026, 04:56 PM IST")
        self.assertEqual(format_ist_csv("2026-12-20T18:45:00Z"), "21 Dec 2026, 12:15 AM IST")
        self.assertEqual(format_ist_csv("2026-12-21T06:30:00Z"), "21 Dec 2026, 12:00 PM IST")

        trip_id = self.create_trip()
        resp = self.client.post(
            f"/trips/{trip_id}/events",
            json={
                "event_code": "demand_entry_recorded",
                "occurred_at": "2026-12-21T16:56:00+05:30",
            },
            headers={"X-Recorded-By": "=Ops"},
        )
        self.assertEqual(resp.status_code, 201, resp.text)

        # Verify UTC is stored internally in SQLite.
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT occurred_at, recorded_at FROM events WHERE trip_id = ?;",
                (trip_id,),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row[0], "2026-12-21T11:26:00Z")
        self.assertTrue(row[1].endswith("Z"))

        csv_resp = self.client.get(f"/trips/{trip_id}/timeline.csv")
        self.assertEqual(csv_resp.status_code, 200)
        self.assertEqual(csv_resp.headers["content-type"], "text/csv; charset=utf-8")

        rows = list(csv.reader(io.StringIO(csv_resp.text)))
        self.assertEqual(rows[0], ["#", "Event", "Occurred At", "Recorded At", "Recorded By"])
        self.assertEqual(rows[1][0], "1")
        self.assertEqual(rows[1][1], "Demand Entry Recorded")
        self.assertEqual(rows[1][2], "21 Dec 2026, 04:56 PM IST")
        self.assertTrue(rows[1][3].endswith(" IST"))
        self.assertEqual(rows[1][4], "'=Ops")

    def test_rule_10_all_error_envelopes_are_plain_json_without_422(self) -> None:
        self.assert_error(
            self.client.post("/trips", content="{bad json", headers={"Content-Type": "application/json"}),
            400,
        )
        self.assert_error(
            self.client.post("/trips", content="", headers={"Content-Type": "application/json"}),
            400,
        )
        self.assert_error(
            self.client.post("/trips", json=["not", "an", "object"]),
            400,
        )
        self.assert_error(self.client.get("/trips/abc/events"), 400)
        self.assert_error(self.client.get("/trips/9999/events"), 404)
        self.assert_error(self.client.get("/trips/9999/next-event"), 404)
        self.assert_error(self.client.get("/trips/9999/timeline.csv"), 404)
        self.assert_error(self.client.post("/trips/9999/close"), 404)
        self.assert_error(self.client.get("/no-such-route"), 404)
        self.assert_error(self.client.delete("/catalogue"), 405)
        self.assert_error(self.client.get("/trips/99999999999999999999999999/events"), 404)

    def test_csv_reflects_updated_catalogue_name(self) -> None:
        trip_id = self.create_trip()
        self.assertEqual(
            self.client.put("/catalogue/demand_entry_recorded", json={"name": "Demand Captured"}).status_code,
            200,
        )
        resp = self.client.post(
            f"/trips/{trip_id}/events",
            json={"event_code": "demand_entry_recorded", "occurred_at": _ts(-60)},
        )
        self.assertEqual(resp.status_code, 201)
        rows = list(csv.reader(io.StringIO(self.client.get(f"/trips/{trip_id}/timeline.csv").text)))
        self.assertEqual(rows[1][1], "Demand Captured")

    def test_concurrent_gate_register_no_allows_only_one_trip(self) -> None:
        trip_1 = self.create_trip()
        trip_2 = self.create_trip(origin="Kochi", destination="Nagpur")
        self.advance_to_step(trip_1, last_step=5)
        self.advance_to_step(trip_2, last_step=5)

        barrier = threading.Barrier(2)
        results: list[int] = []
        lock = threading.Lock()

        def submit(trip_id: int) -> None:
            with TestClient(self.app) as thread_client:
                barrier.wait()
                resp = thread_client.post(
                    f"/trips/{trip_id}/events",
                    json={
                        "event_code": "gate_entry_recorded",
                        "occurred_at": _ts(-30),
                        "attributes": {"gate_register_no": "GR-RACE-99"},
                    },
                )
                with lock:
                    results.append(resp.status_code)

        t1 = threading.Thread(target=submit, args=(trip_1,))
        t2 = threading.Thread(target=submit, args=(trip_2,))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self.assertEqual(sorted(results), [201, 409])

    def test_concurrent_idempotent_retry_records_event_once(self) -> None:
        trip_id = self.create_trip()
        occurred = _ts(-60)
        barrier = threading.Barrier(2)
        responses: list[tuple[int, dict]] = []
        lock = threading.Lock()

        def submit() -> None:
            with TestClient(self.app) as thread_client:
                barrier.wait()
                resp = thread_client.post(
                    f"/trips/{trip_id}/events",
                    json={
                        "event_code": "demand_entry_recorded",
                        "occurred_at": occurred,
                        "request_id": "req-race-1",
                    },
                )
                with lock:
                    responses.append((resp.status_code, resp.json()))

        t1 = threading.Thread(target=submit)
        t2 = threading.Thread(target=submit)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self.assertEqual([r[0] for r in responses], [201, 201])
        self.assertEqual(responses[0][1], responses[1][1])
        self.assertEqual(len(self.client.get(f"/trips/{trip_id}/events").json()), 1)


if __name__ == "__main__":
    unittest.main()
