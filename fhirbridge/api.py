"""OpenAPI-first synthetic interface engine."""

import json
import os
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated, Literal

from fastapi import Body, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from . import hl7
from .db import Audit, Base, Key, Record, Review, database, write
from .mapping import translate
from .models import Day, Entry, Envelope, Observation, Patient, Resolution, Resource
from .service import Problem, fail, ingest, norm, resolve

Kind = Literal["Patient", "Appointment", "Observation"]
Limit = Annotated[int, Query(ge=1, le=500)]
Offset = Annotated[int, Query(ge=0)]
WRITE_RESPONSES = {
    200: {
        "description": "Committed or replayed. Entries include zero-based index, location and action.",
        "content": {
            "application/json": {
                "example": {
                    "status": "committed",
                    "entries": [
                        {
                            "index": 0,
                            "location": "Patient/11111111-1111-4111-8111-111111111111",
                            "action": "created",
                        }
                    ],
                }
            }
        },
    },
    202: {
        "description": "No resources committed. Inspect GET /reviews and resolve the hold.",
        "content": {
            "application/json": {
                "example": {
                    "status": "pending",
                    "review_id": "22222222-2222-4222-8222-222222222222",
                    "index": 0,
                }
            }
        },
    },
    409: {
        "description": "Identity, replay or immutable resource conflict. Transaction rolled back."
    },
    422: {"description": "Validation failed. Inspect issues[].index, path and message."},
}


def public(row: Record) -> dict:
    return {"id": row.id, **row.body}


def report(result: dict) -> JSONResponse:
    return JSONResponse(result, status_code=202 if result["status"] == "pending" else 200)


def validate_bundle(bundle: Envelope) -> list[Entry]:
    issues = []
    entries = []
    seen = set()
    patients = set()
    for i, entry in enumerate(bundle.entry):
        if entry.fullUrl:
            if entry.fullUrl in seen:
                issues.append({"index": i, "message": "Duplicate fullUrl"})
            seen.add(entry.fullUrl)
            if isinstance(entry.resource, Patient):
                patients.add(entry.fullUrl)
        entries.append(Entry(resource=entry.resource, fullUrl=entry.fullUrl))
    if not issues:
        for i, entry in enumerate(entries):
            r = entry.resource
            if not isinstance(r, Patient):
                ref = r.subject if isinstance(r, Observation) else r.participant[0].actor
                if ref.reference.startswith("urn:") and ref.reference not in patients:
                    issues.append({"index": i, "message": "Unknown local patient"})
    if issues:
        raise Problem(422, issues)
    return entries


def create_app(url: str | None = None) -> FastAPI:
    engine = database(
        url or os.getenv("DATABASE_URL", "postgresql+psycopg://postgres@localhost/bridge")
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        Base.metadata.create_all(engine)
        try:
            yield
        finally:
            engine.dispose()

    app = FastAPI(
        title="fhirbridge",
        version="1.0.0",
        description="Synthetic R4 subset and ER7 intake. No real patient data.",
        lifespan=lifespan,
    )
    app.state.engine = engine

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request: Request, exc: RequestValidationError):
        if request.url.path == "/hl7":
            return PlainTextResponse(hl7.ack("", 100, "Expected ER7 text"), 422)
        issues = []
        for error in exc.errors():
            path = error["loc"]
            index = path[2] if len(path) > 2 and path[1] == "entry" else None
            issues.append({"index": index, "path": path, "message": error["msg"]})
        return JSONResponse({"status": "rejected", "issues": issues}, status_code=422)

    @app.exception_handler(Problem)
    async def problem_handler(_, exc: Problem):
        return JSONResponse(
            {"status": "rejected", "issues": exc.issues}, status_code=exc.status
        )

    @app.get("/healthz")
    def health() -> dict:
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
        except SQLAlchemyError as exc:
            raise fail(503, "Database unavailable") from exc
        return {"status": "ok", "database": engine.dialect.name}

    @app.post("/fhir/Bundle", tags=["Ingest"], responses=WRITE_RESPONSES)
    def bundle(body: Envelope) -> JSONResponse:
        """Atomic POST entries. See TransactionEntry schema and samples for the closed profile."""
        entries = validate_bundle(body)
        key = json.dumps([body.identifier.system, body.identifier.value])
        with write(engine) as s:
            return report(
                ingest(
                    s,
                    "bundle",
                    key,
                    body.model_dump(),
                    entries,
                    {"bundle": body.identifier.model_dump()},
                )
            )

    @app.post("/fhir/{kind}", tags=["Ingest"], responses=WRITE_RESPONSES)
    def create(
        kind: Kind,
        body: Resource,
        idempotency_key: Annotated[str | None, Header(min_length=1, max_length=200)] = None,
    ) -> JSONResponse:
        if body.resourceType != kind:
            raise fail(422, "Mismatched resource type")
        with write(engine) as s:
            return report(
                ingest(
                    s, "direct", idempotency_key, body.model_dump(), [Entry(resource=body)], {}
                )
            )

    @app.post(
        "/hl7",
        response_class=PlainTextResponse,
        tags=["Ingest"],
        responses={
            202: {"description": "AA: held for review; see X-Review-ID"},
            409: {"description": "AE: control ID or resource conflict"},
            422: {"description": "AE/AR: invalid or unsupported message"},
            503: {"description": "AE: database unavailable"},
        },
    )
    def receive(raw: Annotated[str, Body(media_type="text/plain")]) -> PlainTextResponse:
        """ER7 text. Read MSA-1 as well as HTTP status; AA includes durable review holds."""
        try:
            key, entries, context = translate(hl7.parse(raw))
            canonical = raw.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
            with write(engine) as s:
                result = ingest(s, "hl7", key, canonical, entries, context)
            if result["status"] == "pending":
                return PlainTextResponse(
                    hl7.ack(raw, 0, "Queued for review"),
                    202,
                    headers={"X-Review-ID": result["review_id"]},
                )
            return PlainTextResponse(hl7.ack(raw))
        except hl7.Invalid as exc:
            return PlainTextResponse(hl7.ack(raw, exc.code, str(exc)), 422)
        except ValidationError:
            return PlainTextResponse(hl7.ack(raw, 102, "Invalid mapped resource"), 422)
        except Problem as exc:
            return PlainTextResponse(
                hl7.ack(raw, 205 if exc.status == 409 else 204, "Ingest rejected"), exc.status
            )
        except SQLAlchemyError:
            return PlainTextResponse(hl7.ack(raw, 207, "Storage failure"), 503)

    @app.get("/fhir/{kind}/{rid}", tags=["Read"])
    def read(kind: Kind, rid: str) -> dict:
        with Session(engine) as s:
            row = s.get(Record, rid)
            if not row or row.kind != kind:
                raise fail(404, "Unknown resource")
            return public(row)

    @app.get("/fhir/{kind}", tags=["Read"])
    def search(
        kind: Kind,
        identifier: str | None = None,
        name: str | None = None,
        date: Day | None = None,
        limit: Limit = 100,
        offset: Offset = 0,
    ) -> dict:
        """Identifier value or system|value; name searches patient (including linked patient); exact local day."""
        query = select(Record).where(Record.kind == kind)
        if date:
            query = query.where(Record.day == date)
        if identifier is not None:
            keys = select(Key.target).where(Key.kind == kind)
            system, sep, value = identifier.partition("|")
            if sep:
                keys = keys.where(Key.system == system)
            query = query.where(
                Record.id.in_(keys.where(Key.value == (value if sep else system)))
            )
        if name is not None:
            named = select(Record.id).where(
                Record.kind == "Patient", Record.name.contains(norm(name), autoescape=True)
            )
            query = query.where((Record.id if kind == "Patient" else Record.patient).in_(named))
        with Session(engine) as s:
            rows = s.scalars(query.order_by(Record.id).limit(limit).offset(offset))
            return {
                "resourceType": "Bundle",
                "type": "searchset",
                "entry": [{"resource": public(r)} for r in rows],
            }

    @app.get("/patients/{rid}/timeline", tags=["Read"])
    def timeline(rid: str) -> dict:
        with Session(engine) as s:
            row = s.get(Record, rid)
            if not row or row.kind != "Patient":
                raise fail(404, "Unknown patient")
            events = [public(r) for r in s.scalars(select(Record).where(Record.patient == rid))]
            events.sort(
                key=lambda e: (
                    datetime.fromisoformat(e.get("start") or e["effectiveDateTime"]),
                    e["id"],
                )
            )
            return {"patient": public(row), "events": events}

    @app.get("/reviews", tags=["Operations"])
    def reviews(
        state: Literal["open", "resolved"] = "open", limit: Limit = 100, offset: Offset = 0
    ) -> list[dict]:
        with Session(engine) as s:
            rows = s.scalars(
                select(Review)
                .where(Review.state == state)
                .order_by(Review.created, Review.id)
                .limit(limit)
                .offset(offset)
            )
            return [
                {
                    "id": r.id,
                    "state": r.state,
                    "created": r.created,
                    "source": r.source,
                    "index": r.position,
                    "incoming": r.entries[r.position]["resource"],
                    "candidates": r.candidates,
                    "choices": r.choices,
                }
                for r in rows
            ]

    @app.post("/reviews/{rid}/resolve", tags=["Operations"], responses=WRITE_RESPONSES)
    def decide(rid: str, body: Resolution) -> JSONResponse:
        with write(engine) as s:
            return report(resolve(s, rid, body))

    @app.get("/audit", tags=["Operations"])
    def audit(
        target: str | None = None,
        source: str | None = None,
        limit: Limit = 100,
        offset: Offset = 0,
    ) -> list[dict]:
        query = select(Audit)
        if target:
            query = query.where(Audit.target == target)
        if source:
            query = query.where(Audit.source == source)
        with Session(engine) as s:
            rows = s.scalars(query.order_by(Audit.sequence).limit(limit).offset(offset))
            return [
                {k: getattr(row, k) for k in Audit.__table__.columns.keys()} for row in rows
            ]

    return app


app = create_app()
