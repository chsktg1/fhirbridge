import pytest

from fhirbridge.hl7 import Invalid, ack, parse
from fhirbridge.mapping import translate


@pytest.mark.parametrize("sep", ["\n", "\r", "\r\n"])
def test_fields(sample, sep):
    msg = parse(sample("admit.hl7").replace("\n", sep))
    assert msg.control == "SYN-A01"
    assert msg.visit.get(19) == "VIS-1"
    assert msg.patient.get(5, 2) == "Aster"
    assert msg.patient.get(99) == ""
    assert translate(msg)[2]["location"] == "SIM"


def test_custom_and_escapes(sample):
    raw = (
        sample("update.hl7")
        .replace("|", "!")
        .replace("^", "%")
        .replace("Demo", r"\S\\T\\R\\E\Demo")
    )
    m = parse(raw)
    assert m.visit is None
    assert m.patient.get(5) == "Orbit!%&~\\Demo"
    assert "MSA!AA!SYN-A08!" in ack(raw)


def test_obx(sample):
    msg = parse(sample("results.hl7"))
    assert len(msg.observations) == 2
    _, rows, _ = translate(msg)
    assert rows[1].resource.valueQuantity.value == 78
    assert rows[1].resource.code.coding[0].system == "http://loinc.org"
    assert rows[2].resource.valueString == "alpha|beta"
    assert rows[2].resource.effectiveDateTime == "2026-03-18T13:25:00+00:00"


@pytest.mark.parametrize(
    ("before", "after", "code"),
    [
        ("ADT^A01", "ADT^A03", 200),
        ("2.5", "2.9", 203),
        ("PID", "ZZZ", 100),
        ("Orbit", "", 101),
        ("Orbit", "Orbit\\Z\\", 102),
        ("ADT^A01", "ORU^R01", 101),
    ],
)
def test_bad_message(sample, before, after, code):
    with pytest.raises(Invalid) as err:
        parse(
            sample("update.hl7")
            .replace("ADT^A08", "ADT^A01")
            .replace(r"Orbit\F\Demo", "Orbit")
            .replace(before, after)
        )
    assert err.value.code == code


def test_missing_header():
    with pytest.raises(Invalid):
        parse("PID|1")
    assert "MSA|AR|" in ack("", 100, "Missing header")
