# Freight Trip Events Service

A small JSON HTTP service built with **FastAPI** and **SQLite** that records freight trip lifecycle events in a fixed order and enforces all ordering, uniqueness, timestamp, agreement, retry, catalogue, closing, and CSV export rules.

## Run in under 5 minutes

**Prerequisites:** Python 3.10+

```bash
# 1. Clone the repository and enter the folder
git clone <your-repo-url>
cd freight-trip-events

# 2. (Optional) create and activate a virtual environment
python -m venv .venv
# Windows (PowerShell): .venv\Scripts\Activate.ps1
# macOS / Linux:        source .venv/bin/activate

# 3. Install dependencies
pip install -r requirements.txt

# 4. Start the server
python -m uvicorn app.main:app --reload
```

The API runs at `http://127.0.0.1:8000` with:
- **Simple visual demo UI:** `http://127.0.0.1:8000/` (click through creating a trip, recording agreement & events, testing rule violations, downloading CSV, and closing the trip)
- **Interactive OpenAPI / Swagger docs:** `http://127.0.0.1:8000/docs`

On startup, the service automatically creates `freight_events.db` (configurable via the `FREIGHT_DB_PATH` environment variable) and seeds the 7 fixed-order catalogue events.

## Quick try with `curl`

```bash
# Create a trip
curl -X POST http://127.0.0.1:8000/trips \
  -H "Content-Type: application/json" \
  -d '{"origin":"Mumbai","destination":"Bengaluru"}'

# Record the trip agreement (required before capacity_lock_confirmed)
curl -X POST http://127.0.0.1:8000/trips/1/agreement \
  -H "Content-Type: application/json" \
  -d '{"delivery_date":"2026-12-30","terms":"Net 30 freight terms"}'

# Record an event (optional X-Recorded-By header sets CSV "Recorded By")
curl -X POST http://127.0.0.1:8000/trips/1/events \
  -H "Content-Type: application/json" \
  -H "X-Recorded-By: Ops Team" \
  -d '{"event_code":"demand_entry_recorded","occurred_at":"2026-12-21T16:56:00+05:30","request_id":"r-1001"}'

# Check the next required event
curl http://127.0.0.1:8000/trips/1/next-event

# List recorded events (stored and returned in UTC)
curl http://127.0.0.1:8000/trips/1/events

# Export timeline CSV (times rendered in IST 12-hour AM/PM format)
curl http://127.0.0.1:8000/trips/1/timeline.csv

# Close the trip (returns 409 listing missing events if incomplete)
curl -X POST http://127.0.0.1:8000/trips/1/close

# Inspect / update the event catalogue
curl http://127.0.0.1:8000/catalogue
curl -X PUT http://127.0.0.1:8000/catalogue/demand_entry_recorded \
  -H "Content-Type: application/json" \
  -d '{"name":"Demand Logged"}'
```

## Endpoints

| Method & Path | Purpose |
|---|---|
| `POST /trips` | Create a trip (`{origin, destination, planned_start?, planned_end?}`) -> `201 {trip_id, status: "open"}` |
| `POST /trips/{id}/agreement` | Record/update the trip agreement (`{delivery_date, terms}`) -> `200` |
| `POST /trips/{id}/events` | Record an event (`{event_code, occurred_at, attributes?, occurrence_id?, request_id?}`) -> `201 {event_id, recorded_at}` |
| `GET /trips/{id}/events` | List trip events in sequence order with UTC `occurred_at` and `recorded_at` |
| `GET /trips/{id}/next-event` | Return `{next: {code, name}}` or `{next: null}` |
| `GET /trips/{id}/timeline.csv` | Download CSV with columns `#, Event, Occurred At, Recorded At, Recorded By` (IST) |
| `POST /trips/{id}/close` | Close trip (`200`), or `409` listing every missing event |
| `GET /catalogue` | List all catalogue events in sequence order |
| `PUT /catalogue/{code}` | Edit `name` and/or `active` (`409` when trying to deactivate a fixed-sequence event) |
| `GET /health` | Liveness check returning `{"status": "ok"}` |

## Running the tests

No extra test runner is required—the suite uses Python's built-in `unittest` module with `fastapi.testclient.TestClient` (`httpx`):

```bash
python -m unittest discover -s tests -v
```

### What the tests cover

28 tests across 7 test classes verify:

- **Trips & lifecycle:** creating trips with optional planned times, full 1–7 lifecycle including multiple `loading_completed` records, `next-event` progression to `null`, `GET /` demo UI HTML check, health check, `GET /trips/{id}` closed status check, and persistence across app restarts.
- **Order & uniqueness (Rules 1–2):** rejecting skipped events with the exact plain-English message (`"Demand Entry Recorded has to be recorded first."`), enforcing order checks before attribute checks, blocking duplicate events 1–6, requiring a new `occurrence_id` for each `loading_completed`.
- **Timestamps (Rule 3):** requiring valid timezone-aware ISO-8601 `occurred_at`, rejecting timestamps more than 2 minutes in the future while accepting clock skew within 2 minutes, rejecting timestamps earlier than the previous event while allowing equal times.
- **Attributes & agreement (Rules 4–5):** requiring non-empty `vehicle_no`, globally unique case-insensitive `gate_register_no`, strictly positive finite numeric `quantity` (rejecting `0`, negatives, strings, booleans, `null`, and `NaN`), requiring an agreement before `capacity_lock_confirmed`, allowing agreement updates prior to lock and refusing changes afterward.
- **Idempotent retries (Rule 6):** returning the original `201 {event_id, recorded_at}` for duplicate `request_id` (including equivalent timezone offsets, `gate_entry_recorded`, `loading_completed`, and post-close retries) without creating duplicates; returning `409` when a `request_id` is reused for a different trip or payload.
- **Catalogue (Rule 7):** listing events in order, renaming events and verifying live updates in `next-event`, error messages, and CSV export; refusing deactivation of fixed-sequence events; blocking recording of an inactive event (verified by setting `active = 0` directly in SQLite).
- **Close, CSV, errors & concurrency (Rules 8–10):** listing all missing events on incomplete close, locking closed trips against new events/agreements, verifying internal UTC storage vs. IST 12-hour AM/PM CSV output (`21 Dec 2026, 04:56 PM IST`), `X-Recorded-By` and CSV formula-injection neutralization, ensuring every error (including malformed JSON, bad path params, unknown routes, wrong methods, and oversized trip IDs) returns `{"error": "..."}` with `400`/`404`/`405`/`409` and never `422` or stack traces, plus multi-threaded race tests for `gate_register_no` uniqueness and `request_id` idempotency.

## Project layout

```
app/
  db.py          # SQLite schema, indexes, WAL config, catalogue seeding
  time_utils.py  # UTC/IST parsing, exact epoch-microsecond comparison, formatting
  service.py     # All business rules inside BEGIN IMMEDIATE transactions
  main.py        # FastAPI routes, OpenAPI examples, plain-English error handlers
  static/
    index.html   # Single-page visual demo UI served at /
tests/
  test_api.py    # 28 end-to-end, edge-case, and concurrency tests
```
