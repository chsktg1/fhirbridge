import pytest
from pydantic import ValidationError

from fhirbridge.models import Envelope


@pytest.mark.parametrize(
    ("index", "field", "value"),
    [
        (0, "birthDate", "2023-02-29"),
        (0, "birthDate", "2999-01-01"),
        (0, "birthDate", "2000"),
        (0, "name", []),
        (0, "identifier", [{"system": 4, "value": "x"}]),
        (0, "unknown", 1),
        (1, "end", "2026-03-18T12:59:00Z"),
        (1, "status", "complete"),
        (1, "participant", []),
        (2, "effectiveDateTime", "2026-01-01T02:00:00"),
        (2, "effectiveDateTime", "2026-02-30T02:00:00Z"),
        (2, "effectiveDateTime", "2026-01-01T02:00:00+14:01"),
        (2, "valueString", "two values"),
        (2, "code", {"coding": [{"system": 2, "code": "abc"}]}),
        (2, "code", {"coding": [{"system": "not a URI", "code": "abc"}]}),
        (2, "valueQuantity", {"value": "3", "unit": "mm"}),
        (2, "valueQuantity", None),
        (2, "subject", {"reference": "Practitioner/123"}),
    ],
)
def test_rejected(sample, index, field, value):
    tx = sample("happy.json")
    tx["entry"][index]["resource"][field] = value
    with pytest.raises(ValidationError):
        Envelope.model_validate(tx)


def test_required(sample):
    tx = sample("happy.json")
    del tx["entry"][0]["resource"]["birthDate"]
    with pytest.raises(ValidationError):
        Envelope.model_validate(tx)
