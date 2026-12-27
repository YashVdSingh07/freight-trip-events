# Design Notes

## Assumptions and decisions

1. **Timezone offsets are required on `occurred_at` (and optional `planned_start` / `planned_end`).**
   Naive timestamps like `2026-12-21T10:30:00` are ambiguous between IST and UTC. Rejecting them with `400` prevents silent 5.5-hour errors in freight timelines. Offset timestamps (e.g., `+05:30` or `Z`) are normalized and stored in UTC internally.

2. **Rule evaluation order on `POST /trips/{id}/events`.**
   `request_id` idempotency is checked **first** (right after verifying the trip exists) so that retrying a previously succeeded event returns the original `201 {event_id, recorded_at}` instead of falsely tripping "already recorded", "gate register already used", or "trip closed". Sequence order is checked **before** event-specific attribute checks so skipping ahead always returns `409 "<Event Name> has to be recorded first."` even if the caller omits optional/later attributes.

3. **Reusing a `request_id` with a different payload.**
   Each stored event saves a SHA-256 fingerprint of `(trip_id, event_code, occurred_at_us, normalized_attributes, occurrence_id)`. Identical retries (even if the same instant is written in `+05:30` vs `Z`, or `vehicle_no` has extra whitespace) return the original `201` result. Reusing the same `request_id` for a different trip or different event payload returns `409` so accidental key collisions fail loudly instead of silently returning the wrong `event_id`. Failed requests do not consume a `request_id`, so a client can fix a validation error and retry with the same ID.

4. **Rule 3 HTTP status split.**
   Missing, malformed, naive, or future `occurred_at` (beyond the 2-minute clock skew) is treated as invalid request input (`400`). An `occurred_at` earlier than an already-recorded event depends on trip state, so it is treated as a rule conflict (`409`). Equal timestamps are allowed.

5. **`gate_register_no` uniqueness.**
   Values are trimmed and enforced unique across **all** trips case-insensitively (`COLLATE NOCASE` unique partial index in SQLite), preventing `"GR-101"` and `" gr-101 "` from slipping through as duplicates.

6. **`loading_completed` and `next-event`.**
   `loading_completed` requires a non-empty `occurrence_id` and a finite numeric `quantity > 0` (booleans, strings, `0`, negatives, and `NaN`/`Infinity` are rejected with `400`). Once at least one `loading_completed` event is recorded, `GET /trips/{id}/next-event` returns `{"next": null}` because the trip satisfies the closing requirement—though additional `loading_completed` events with new `occurrence_id`s remain allowed until the trip is closed.

7. **Agreement updates and locking.**
   An agreement can be updated via `POST /trips/{id}/agreement` before `capacity_lock_confirmed` is recorded, since commercial terms may be revised while negotiating. Once `capacity_lock_confirmed` is recorded (or the trip is closed), updating the agreement is refused with `409`.

8. **Closed trips are immutable.**
   After `POST /trips/{id}/close` succeeds, new events, agreement changes, and repeat close calls return `409` (retries of already-committed events via `request_id` still return their original `201` result).

9. **CSV `Recorded By` column.**
   Because the spec has no authentication or user field in the JSON body (and asks to keep exact body field names), `POST /trips/{id}/events` reads an optional `X-Recorded-By` HTTP header and defaults to `"system"` if omitted. Leading `=`, `+`, `-`, or `@` characters are prefixed with `'` to neutralize spreadsheet formula injection while preserving normal text.

10. **Error formatting.**
    Every failure—including FastAPI path-parameter validation (which defaults to `422 {"detail": ...}`), invalid JSON, `NaN`/`Infinity` JSON constants, unknown routes, and wrong HTTP methods—is mapped to `400`/`404`/`405`/`409` with `{"error": "..."}` in plain sentences and no stack traces or internal codes.

11. **Database choice and concurrency.**
    SQLite with `WAL` mode, `PRAGMA foreign_keys = ON`, explicit `BEGIN IMMEDIATE` transactions, and partial unique indexes enforces all invariants at both the service and database layers without external setup.

12. **Catalogue renames.**
    Renaming a catalogue event via `PUT /catalogue/{code}` updates the single source of truth in the `catalogue` table, so `GET /catalogue`, `GET /trips/{id}/next-event`, error messages, and `GET /trips/{id}/timeline.csv` all reflect the new name immediately.

13. **Helper routes alongside the required API.**
    In addition to the exact endpoints specified in the brief, the app includes `GET /health` (liveness check), `GET /` (a minimal single-page HTML demo UI, hidden from `/docs`), and `GET /trips/{id}` (hidden from `/docs`) so the demo UI can display a trip's true `open`/`closed` status when reloading an existing trip. None of these alter the required paths or field names.

## Questions for the product owner

1. **Agreement revisions after capacity lock:** Once `capacity_lock_confirmed` is recorded, can operations amend the delivery date or terms (with a revision history / audit trail), or must the trip be cancelled and recreated?
2. **Global scope of `gate_register_no`:** Should `gate_register_no` be unique forever across the entire company, or scoped per warehouse/gate/calendar year? Gate registers at physical yards often reset annually or per facility.
3. **Corrections and reversals:** Mistakes happen on the dock (wrong `vehicle_no`, typo in `quantity`, wrong `occurred_at`). Do you want append-only compensating/void events, or edit-with-audit-log?
4. **`loading_completed` timestamps across docks:** If two loading bays finish slightly out of order and report events seconds apart, should `occurred_at` monotonicity allow a small tolerance (or apply only across different event steps 1–6 rather than repeated `loading_completed` rows)?
5. **Retry semantics for mismatched payloads:** If a client retries an existing `request_id` with an identical `event_code` and `trip_id` but a slightly different `occurred_at` (for example, regenerated client-side on retry), should it return the original `201` result or reject with `409`?
6. **Authentication and `Recorded By`:** Which identity system supplies `Recorded By` in the CSV (user account, API key/service principal, or dispatcher name), and should role permissions restrict who can edit the catalogue or close trips?

## What I would build next

1. **PostgreSQL + Alembic migrations:** Move from SQLite to Postgres for horizontal scaling and proper versioned schema migrations, keeping the same unique partial indexes and transactional guarantees.
2. **Authentication, RBAC, and audit log:** Identify callers via JWT/API keys to populate `Recorded By` authoritatively, restrict `PUT /catalogue/{code}` to admins, and log every rejected/accepted state change (including agreement revisions and catalogue edits).
3. **Pagination, filtering, and richer trip summary endpoint:** Add `GET /trips` with status/date/origin/destination filters and cursor pagination, and expand `GET /trips/{id}` to also include the agreement and event summary counts.
4. **Structured observability & webhooks:** Add request correlation IDs, structured JSON logs, Prometheus metrics, and outbox-backed webhooks so downstream billing/ERP systems react when a trip closes.
5. **CI pipeline:** Run unit tests, linting (`ruff`), and type checking (`mypy`) automatically on every pull request.

## AI note

- **Tool used:** Antigravity (Gemini) for planning, building the FastAPI/SQLite service, writing tests, drafting docs, and adding a small visual demo page.
- **Two cases where the initial result was weak or incomplete, and how I caught and fixed them:**
  1. *Swagger `/docs` had no JSON input box on `POST`/`PUT` endpoints:* When I tested `POST /trips` in `/docs` and clicked Execute, it sent an empty body and returned `400 {"error": "Request body is required and must be a JSON object."}`. I noticed this while testing the running server in the browser and fixed it by adding OpenAPI `requestBody` examples in `app/main.py` while keeping strict manual JSON validation (so FastAPI never falls back to `422` errors).
  2. *Demo UI showed stale/hidden feedback when testing manually:* After asking for a simple UI to demo the workflow, clicking **Try Deactivating** appeared to do nothing because the red `409` banner rendered off-screen at the top, and reloading a closed trip still showed `OPEN` because the UI didn't fetch the real status from the database. I noticed both bugs by clicking through the page and fixed them with a floating banner + inline error box and a `GET /trips/{id}` status helper backed by an automated test.
