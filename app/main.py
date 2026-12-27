"""FastAPI HTTP service for recording freight trip events."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.db import DEFAULT_DB_PATH, Database
from app.service import ApiError, FreightEventService

DEMO_PAGE_PATH = Path(__file__).parent / "static" / "index.html"


def _reject_json_constant(constant: str) -> Any:
    raise ApiError(
        400,
        f"The request body contains an invalid numeric value ({constant}). Send valid JSON numbers only.",
    )


async def _parse_json_object(request: Request) -> dict[str, Any]:
    raw_body = await request.body()
    if not raw_body or not raw_body.strip():
        raise ApiError(400, "Request body is required and must be a JSON object.")

    try:
        text = raw_body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ApiError(400, "Request body must be valid UTF-8 encoded JSON.") from exc

    try:
        data = json.loads(text, parse_constant=_reject_json_constant)
    except json.JSONDecodeError as exc:
        raise ApiError(400, "Request body is not valid JSON. Check the syntax and try again.") from exc

    if not isinstance(data, dict):
        raise ApiError(400, "Request body must be a JSON object.")
    return data


def _plain_http_message(status_code: int) -> str:
    if status_code == 404:
        return "The requested resource was not found. Check the URL and try again."
    if status_code == 405:
        return "That HTTP method is not allowed for this URL. Check the endpoint method and try again."
    if status_code == 400:
        return "The request could not be understood. Check the request format and try again."
    return "The request could not be completed. Please try again."


def create_app(db_path: str | None = None) -> FastAPI:
    """Create and configure the FastAPI application."""
    resolved_db_path = db_path or DEFAULT_DB_PATH
    database = Database(resolved_db_path)
    service = FreightEventService(database)

    application = FastAPI(
        title="Freight Trip Events Service",
        version="1.0.0",
        description="Records freight trip lifecycle events in a fixed order and enforces business rules.",
    )
    application.state.db = database
    application.state.service = service

    @application.exception_handler(ApiError)
    async def api_error_handler(_request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"error": exc.message})

    @application.exception_handler(RequestValidationError)
    async def validation_error_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
        # Convert FastAPI's default 422 envelope into a plain 400 {"error": "..."} response.
        errors = exc.errors()
        if errors and any(err.get("loc", [None])[-1] == "trip_id" for err in errors):
            message = "Trip ID must be a whole number. Check the URL and try again."
        else:
            message = "The request contains invalid values. Check the URL and fields and try again."
        return JSONResponse(status_code=400, content={"error": message})

    @application.exception_handler(StarletteHTTPException)
    async def http_exception_handler(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": _plain_http_message(exc.status_code)},
        )

    @application.exception_handler(Exception)
    async def unhandled_exception_handler(_request: Request, _exc: Exception) -> JSONResponse:
        return JSONResponse(
            status_code=500,
            content={"error": "Something went wrong on the server. Please try again."},
        )

    @application.get("/", include_in_schema=False)
    async def demo_ui() -> FileResponse:
        return FileResponse(DEMO_PAGE_PATH, media_type="text/html; charset=utf-8")

    @application.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @application.post(
        "/trips",
        status_code=201,
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["origin", "destination"],
                            "properties": {
                                "origin": {"type": "string"},
                                "destination": {"type": "string"},
                                "planned_start": {"type": "string"},
                                "planned_end": {"type": "string"},
                            },
                        },
                        "example": {
                            "origin": "Mumbai",
                            "destination": "Bengaluru",
                        },
                    }
                },
            }
        },
    )
    async def create_trip(request: Request) -> JSONResponse:
        payload = await _parse_json_object(request)
        result = service.create_trip(payload)
        return JSONResponse(status_code=201, content=result)

    @application.get("/trips/{trip_id}", include_in_schema=False)
    async def get_trip(trip_id: int) -> JSONResponse:
        result = service.get_trip(trip_id)
        return JSONResponse(status_code=200, content=result)

    @application.post(
        "/trips/{trip_id}/agreement",
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["delivery_date", "terms"],
                            "properties": {
                                "delivery_date": {"type": "string"},
                                "terms": {"type": "string"},
                            },
                        },
                        "example": {
                            "delivery_date": "2026-12-30",
                            "terms": "Net 30 freight terms",
                        },
                    }
                },
            }
        },
    )
    async def record_agreement(trip_id: int, request: Request) -> JSONResponse:
        payload = await _parse_json_object(request)
        result = service.record_agreement(trip_id, payload)
        return JSONResponse(status_code=200, content=result)

    @application.post(
        "/trips/{trip_id}/events",
        status_code=201,
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["event_code", "occurred_at"],
                            "properties": {
                                "event_code": {"type": "string"},
                                "occurred_at": {"type": "string"},
                                "attributes": {"type": "object"},
                                "occurrence_id": {"type": "string"},
                                "request_id": {"type": "string"},
                            },
                        },
                        "example": {
                            "event_code": "demand_entry_recorded",
                            "occurred_at": "2026-12-21T16:56:00+05:30",
                            "request_id": "r-1001",
                        },
                    }
                },
            }
        },
    )
    async def record_event(
        trip_id: int,
        request: Request,
        x_recorded_by: str | None = Header(default=None, alias="X-Recorded-By"),
    ) -> JSONResponse:
        payload = await _parse_json_object(request)
        result = service.record_event(trip_id, payload, recorded_by=x_recorded_by)
        return JSONResponse(status_code=201, content=result)

    @application.get("/trips/{trip_id}/events")
    async def list_events(trip_id: int) -> JSONResponse:
        result = service.list_events(trip_id)
        return JSONResponse(status_code=200, content=result)

    @application.get("/trips/{trip_id}/next-event")
    async def get_next_event(trip_id: int) -> JSONResponse:
        result = service.get_next_event(trip_id)
        return JSONResponse(status_code=200, content=result)

    @application.get("/trips/{trip_id}/timeline.csv")
    async def get_timeline_csv(trip_id: int) -> PlainTextResponse:
        csv_body = service.build_timeline_csv(trip_id)
        return PlainTextResponse(
            content=csv_body,
            status_code=200,
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="trip-{trip_id}-timeline.csv"'
            },
        )

    @application.post("/trips/{trip_id}/close")
    async def close_trip(trip_id: int) -> JSONResponse:
        result = service.close_trip(trip_id)
        return JSONResponse(status_code=200, content=result)

    @application.get("/catalogue")
    async def list_catalogue() -> JSONResponse:
        result = service.list_catalogue()
        return JSONResponse(status_code=200, content=result)

    @application.put(
        "/catalogue/{code}",
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "active": {"type": "boolean"},
                            },
                        },
                        "example": {
                            "name": "Demand Logged",
                        },
                    }
                },
            }
        },
    )
    async def update_catalogue(code: str, request: Request) -> JSONResponse:
        payload = await _parse_json_object(request)
        result = service.update_catalogue_item(code, payload)
        return JSONResponse(status_code=200, content=result)

    return application


app = create_app()
