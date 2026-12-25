"""Dependency-free ER7 parser and application acknowledgments."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import uuid4


class Invalid(ValueError):
    def __init__(self, code: int, reason: str):
        super().__init__(reason)
        self.code = code


@dataclass(frozen=True)
class Segment:
    fields: tuple[str, ...]
    separators: str

    def raw(self, n: int) -> str:
        return self.fields[n] if n < len(self.fields) else ""

    def get(self, n: int, part: int = 1) -> str:
        field, comp, rep, esc, sub = self.separators
        parts = self.raw(n).split(rep)[0].split(comp)
        if part > len(parts):
            return ""
        tokens = parts[part - 1].split(esc)
        if len(tokens) % 2 == 0:
            raise Invalid(102, "Unclosed escape")
        replacements = dict(zip("FSRET", (field, comp, rep, esc, sub)))
        for i in range(1, len(tokens), 2):
            if tokens[i] not in replacements:
                raise Invalid(102, "Unsupported escape")
            tokens[i] = replacements[tokens[i]]
        return "".join(tokens).strip()


@dataclass(frozen=True)
class Message:
    header: Segment
    patient: Segment
    visit: Segment | None
    observations: tuple[Segment, ...]

    @property
    def control(self) -> str:
        return self.header.get(10)


def parse(raw: str) -> Message:
    if "\x00" in raw:
        raise Invalid(102, "Invalid control character")
    lines = [s for s in re.split(r"[\r\n]+", raw) if s]
    if not lines or not lines[0].startswith("MSH") or len(lines[0]) < 9:
        raise Invalid(100, "Expected MSH")
    sep = lines[0][3:8]
    if (
        len(set(sep)) != 5
        or lines[0][8] != sep[0]
        or not re.fullmatch(r"[!-~]{5}", sep)
        or any(c.isalnum() for c in sep)
    ):
        raise Invalid(102, "Invalid delimiters")
    fields = lines[0].split(sep[0])
    fields.insert(1, sep[0])
    h = Segment(tuple(fields), sep)
    if not all(h.get(n) for n in (3, 4, 7, 9, 10, 11, 12)):
        raise Invalid(101, "Missing MSH field")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", h.raw(10)) or set(sep) & set(h.raw(10)):
        raise Invalid(102, "Invalid control ID")
    if h.get(12) not in ("2.3", "2.4", "2.5", "2.5.1"):
        raise Invalid(203, "Unsupported version")
    kind = (h.get(9), h.get(9, 2))
    if kind not in {("ADT", "A01"), ("ADT", "A08"), ("ORU", "R01")}:
        raise Invalid(200, "Unsupported event")
    pid = visit = None
    results: list[Segment] = []
    for line in lines[1:]:
        segment = Segment(tuple(line.split(sep[0])), sep)
        tag = segment.raw(0)
        if tag == "PID" and pid is None:
            pid = segment
        elif tag == "PV1" and pid and not visit and not results:
            visit = segment
        elif tag == "OBX" and pid and kind[0] == "ORU":
            results.append(segment)
        elif tag in ("OBR", "ORC") and pid and kind[0] == "ORU":
            continue
        elif tag == "EVN" and not pid and kind[0] == "ADT":
            continue
        else:
            raise Invalid(100, "Unexpected segment or sequence")
    if not pid or not pid.get(5) or not pid.get(5, 2) or not pid.get(7):
        raise Invalid(101, "Missing PID demographics")
    if kind[0] == "ORU" and not results:
        raise Invalid(101, "Missing OBX")
    return Message(h, pid, visit, tuple(results))


def ack(raw: str, code: int = 0, reason: str = "Accepted") -> str:
    first = re.split(r"[\r\n]", raw.lstrip("\r\n"))[0]
    sep = first[3:8]
    if (
        not first.startswith("MSH")
        or len(set(sep)) != 5
        or not re.fullmatch(r"[!-~]{5}", sep)
        or any(c.isalnum() for c in sep)
    ):
        sep = "|^~\\&"
    f, c, _, _, _ = sep
    fields = first.split(f)

    def field(i: int, default: str = "") -> str:
        return (
            fields[i]
            if len(fields) > i and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", fields[i])
            else default
        )

    event = fields[8].split(c)[1:2] if len(fields) > 8 else []
    trigger = event[0] if event and re.fullmatch("[A-Z][0-9]{2}", event[0]) else ""
    stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S+0000")
    header = f.join(
        [
            "MSH",
            sep[1:],
            "FHIRBRIDGE",
            "LAB",
            field(2),
            field(3),
            stamp,
            "",
            "ACK" + (c + trigger if trigger else ""),
            uuid4().hex,
            field(10, "T"),
            field(11, "2.5"),
        ]
    )
    status = "AA" if not code else ("AR" if code in (100, 200, 203) else "AE")
    safe = "".join(ch if ch not in sep else " " for ch in reason)
    msa = f.join(["MSA", status, field(9), safe])
    err = (
        f.join(["ERR", "", "", c.join([str(code), safe, "HL70357"]), "E"]) + "\r"
        if code
        else ""
    )
    return header + "\r" + msa + "\r" + err
