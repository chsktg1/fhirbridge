"""No HTTP dependencies. Each submission runs inside one write transaction."""

import hashlib
import json
import unicodedata
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import Audit, Key, Receipt, Record, Review, uid
from .models import Appointment, Entry, Observation, Patient, Resolution


class Problem(Exception):
    def __init__(self, status: int, issues: list[dict]):
        self.status = status
        self.issues = issues
        super().__init__(str(issues))


def fail(status: int, msg: str, index: int | None = None) -> Problem:
    return Problem(status, [{"index": index, "message": msg}])


def digest(obj: object) -> str:
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def norm(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def names(body: dict) -> tuple[str, str]:
    n = body["name"][0]
    return norm(n["family"]), norm(" ".join(n["given"]))


def score(incoming: dict, stored: dict) -> int:
    family, given = names(incoming)
    f, g = names(stored)
    return (
        (50 if incoming["birthDate"] == stored["birthDate"] else 0)
        + (30 if family == f else 0)
        + (20 if given == g else 0)
    )


def log(
    s: Session, source: str, context: dict, target: str, field: str, old: object, new: object
) -> None:
    s.add(
        Audit(
            source=source,
            target=target,
            field=field,
            context=context,
            old=None if old is None else {"value": old},
            new=None if new is None else {"value": new},
        )
    )


def lookup(s: Session, body: dict) -> str | None:
    if not body.get("identifier"):
        return None
    key = body["identifier"][0]
    found = s.get(Key, (body["resourceType"], key["system"], key["value"]))
    return found.target if found else None


class Pending(Exception):
    def __init__(self, index: int, candidates: list[dict]):
        self.index = index
        self.candidates = candidates


def identify(s: Session, body: dict, index: int, choices: dict) -> str | None:
    exact = lookup(s, body)
    decision = choices.get(str(index))
    if exact:
        if decision and decision.get("patient_id") != exact:
            raise fail(409, "MRN assigned since review", index)
        if decision:
            current_record = s.get(Record, exact)
            if not current_record or digest(current_record.body) != decision["snapshot"]:
                raise fail(409, "Candidate changed since review", index)
        return exact
    matches = []
    for row in s.scalars(
        select(Record)
        .where(Record.kind == "Patient", Record.day == body["birthDate"])
        .order_by(Record.id)
    ):
        points = score(body, row.body)
        if points >= 70:
            matches.append({"patient_id": row.id, "score": points, "patient": row.body})
    if decision:
        target = decision.get("patient_id")
        if target:
            current = next((m for m in matches if m["patient_id"] == target), None)
            if not current or digest(current["patient"]) != decision["snapshot"]:
                raise fail(409, "Candidate changed since review", index)
        return target
    if not matches:
        return None
    if (
        len(matches) == 1
        and matches[0]["score"] == 100
        and not (body.get("identifier") and matches[0]["patient"].get("identifier"))
    ):
        return matches[0]["patient_id"]
    raise Pending(index, matches)


def persist(
    s: Session,
    body: dict,
    rid: str,
    patient: str | None,
    source: str,
    context: dict,
    index: int,
) -> str:
    kind = body["resourceType"]
    row = s.get(Record, rid)
    if row and row.patient != patient:
        raise fail(409, "Cannot reassign patient", index)
    if row and kind == "Observation":
        if body != row.body:
            raise fail(409, "Immutable observation: use a new identifier", index)
        return "unchanged"
    old = row.body if row else {}
    if kind == "Patient":
        keys = list(old.get("identifier", []))
        for key in body.get("identifier", []):
            if key not in keys:
                keys.append(key)
        body = {**old, **body}
        if keys:
            body["identifier"] = keys
        else:
            body.pop("identifier", None)
    if row and old == body:
        return "unchanged"
    day = body.get("birthDate") or body.get("start") or body["effectiveDateTime"]
    record = row or Record(id=rid, kind=kind, patient=patient)
    record.day = day[:10]
    record.name = " ".join(names(body)) if kind == "Patient" else None
    record.body = body
    s.add(record)
    s.flush()
    for key in body.get("identifier", []):
        if key not in old.get("identifier", []):
            s.add(Key(kind=kind, system=key["system"], value=key["value"], target=rid))
    for field in sorted(old.keys() | body.keys()):
        if old.get(field) != body.get(field):
            log(s, source, context, rid, field, old.get(field), body.get(field))
    s.flush()
    return "updated" if row else "created"


def apply_entries(
    s: Session, entries: list[Entry], source: str, context: dict, token: str, choices: dict
) -> dict:
    refs: dict[str, str] = {}
    results = []
    errors = []
    status = 422
    order = sorted(enumerate(entries), key=lambda x: not isinstance(x[1].resource, Patient))
    for i, entry in order:
        resource = entry.resource
        body = resource.model_dump(exclude_none=True)
        patient = None
        try:
            if isinstance(resource, Patient):
                rid = identify(s, body, i, choices)
            else:
                ref = (
                    resource.subject
                    if isinstance(resource, Observation)
                    else resource.participant[0].actor
                )
                patient = (
                    refs.get(ref.reference)
                    if ref.reference.startswith("urn:")
                    else ref.reference[8:]
                )
                target = s.get(Record, patient) if patient else None
                if not target or target.kind != "Patient":
                    raise fail(422, "Unresolved patient reference", i)
                canonical = {"reference": "Patient/" + target.id}
                if isinstance(resource, Appointment):
                    body["participant"][0]["actor"] = canonical
                else:
                    body["subject"] = canonical
                rid = lookup(s, body)
            rid = rid or str(uuid5(NAMESPACE_URL, f"{token}:{i}"))
            if entry.fullUrl and isinstance(resource, Patient):
                refs[entry.fullUrl] = rid
            action = persist(s, body, rid, patient, source, context, i)
            results.append(
                {"index": i, "location": resource.resourceType + "/" + rid, "action": action}
            )
        except Problem as exc:
            if exc.status == 409:
                status = 409
            errors.extend(exc.issues)
    if errors:
        raise Problem(status, errors)
    return {"status": "committed", "entries": sorted(results, key=lambda x: x["index"])}


def attempt(
    s: Session, entries: list[Entry], source: str, context: dict, token: str, choices: dict
) -> dict:
    try:
        with s.begin_nested():
            return apply_entries(s, entries, source, context, token, choices)
    except Pending as pause:
        review = Review(
            state="open",
            source=source,
            receipt=token,
            context=context,
            entries=[e.model_dump(exclude_none=True) for e in entries],
            choices=choices,
            position=pause.index,
            candidates=pause.candidates,
        )
        s.add(review)
        s.flush()
        log(s, source, context, review.id, "review", None, "open")
        return {"status": "pending", "review_id": review.id, "index": pause.index}


def ingest(
    s: Session,
    source: str,
    key: str | None,
    payload: object,
    entries: list[Entry],
    context: dict,
) -> dict:
    token = digest([source, key]) if key else uid()
    fingerprint = digest(payload)
    prior = s.get(Receipt, token)
    if prior:
        if prior.fingerprint != fingerprint:
            raise fail(409, "Idempotency key reused with different content")
        return prior.response
    response = attempt(s, entries, source, {**context, "submission": token}, token, {})
    s.add(Receipt(id=token, fingerprint=fingerprint, response=response))
    return response


def resolve(s: Session, rid: str, choice: Resolution) -> dict:
    review = s.get(Review, rid)
    if not review:
        raise fail(404, "Unknown review")
    if review.state != "open":
        raise fail(409, "Review already resolved")
    decision = choice.model_dump(exclude_none=True)
    if choice.action == "link":
        candidate = next(
            (c for c in review.candidates if c["patient_id"] == choice.patient_id), None
        )
        if not candidate:
            raise fail(422, "Select a listed candidate")
        decision["snapshot"] = digest(candidate["patient"])
    choices = {**review.choices, str(review.position): decision}
    entries = [Entry.model_validate(e) for e in review.entries]
    result = attempt(s, entries, review.source, review.context, review.receipt, choices)
    review.state = "resolved"
    review.choices = choices
    receipt = s.get(Receipt, review.receipt)
    assert receipt is not None
    receipt.response = result
    log(s, "review", review.context, rid, "review", "open", decision)
    return result
