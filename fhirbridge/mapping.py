"""Translate the synthetic HL7 profile into the shared write model."""

import json
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from uuid import NAMESPACE_URL, uuid5

from .hl7 import Invalid, Message
from .models import MRN, Entry


def timestamp(value: str) -> str:
    if not re.fullmatch(r"\d{14}[+-](?:(?:0\d|1[0-3])[0-5]\d|1400)", value):
        raise Invalid(102, "Expected timestamp with seconds and offset")
    try:
        return datetime.strptime(value, "%Y%m%d%H%M%S%z").isoformat()
    except ValueError as exc:
        raise Invalid(102, "Invalid timestamp") from exc


def translate(msg: Message) -> tuple[str, list[Entry], dict]:
    h, p = msg.header, msg.patient
    key = json.dumps([h.get(3), h.get(4), msg.control])
    sent = timestamp(h.get(7))
    local = uuid5(NAMESPACE_URL, key).urn
    dob = p.get(7)
    if not re.fullmatch(r"\d{8}", dob):
        raise Invalid(102, "Expected YYYYMMDD")
    patient: dict = {
        "resourceType": "Patient",
        "name": [{"family": p.get(5), "given": [p.get(5, 2)]}],
        "birthDate": f"{dob[:4]}-{dob[4:6]}-{dob[6:]}",
    }
    if p.get(3):
        if p.get(3, 4) not in ("", "DEMO") or p.get(3, 5) not in ("", "MR"):
            raise Invalid(103, "Unknown MRN authority or identifier type")
        patient["identifier"] = [{"system": MRN, "value": p.get(3)}]
    if p.get(8):
        try:
            patient["gender"] = {"F": "female", "M": "male", "O": "other", "U": "unknown"}[
                p.get(8)
            ]
        except KeyError as exc:
            raise Invalid(103, "Unsupported sex code") from exc
    entries = [Entry.model_validate({"fullUrl": local, "resource": patient})]
    for i, obx in enumerate(msg.observations, 1):
        if not all(obx.get(n) for n in (2, 3, 5, 11)):
            raise Invalid(101, "Missing OBX field")
        if h.separators[2] in obx.raw(5):
            raise Invalid(102, "Repeated OBX values unsupported")
        system = {"LN": "http://loinc.org", "SCT": "http://snomed.info/sct"}.get(
            obx.get(3, 3), obx.get(3, 3)
        )
        status = {"F": "final", "P": "preliminary", "C": "corrected"}.get(obx.get(11))
        if not status:
            raise Invalid(103, "Unsupported result status")
        obs: dict = {
            "resourceType": "Observation",
            "status": status,
            "subject": {"reference": local},
            "identifier": [
                {
                    "system": "urn:fhirbridge:obx",
                    "value": str(uuid5(NAMESPACE_URL, key + ":" + str(i))),
                }
            ],
            "code": {
                "coding": [
                    {"system": system, "code": obx.get(3), "display": obx.get(3, 2) or None}
                ]
            },
            "effectiveDateTime": timestamp(obx.get(14)) if obx.get(14) else sent,
        }
        if obx.get(2) == "NM":
            try:
                value = float(Decimal(obx.get(5)))
            except (InvalidOperation, ValueError) as exc:
                raise Invalid(102, "Invalid numeric result") from exc
            obs["valueQuantity"] = {"value": value, "unit": obx.get(6)}
        elif obx.get(2) in ("ST", "TX"):
            obs["valueString"] = obx.get(5)
        else:
            raise Invalid(102, "Unsupported OBX value type")
        entries.append(Entry.model_validate({"resource": obs}))
    context = {
        "event": h.get(9) + "^" + h.get(9, 2),
        "sender": h.get(3),
        "facility": h.get(4),
        "control": msg.control,
    }
    if msg.visit:
        context.update(
            patient_class=msg.visit.get(2), location=msg.visit.get(3), visit=msg.visit.get(19)
        )
    return key, entries, context
