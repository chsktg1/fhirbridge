"""Narrow, closed R4 input profiles. Dates stay strings on the wire."""

from datetime import UTC, date, datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

Text = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=256, pattern=r"^[^\x00-\x1f\x7f]+$"
    ),
]
System = Annotated[Text, Field(pattern=r"^[A-Za-z][A-Za-z0-9+.\-]*:\S+$")]
MRN = "urn:fhirbridge:mrn"


def calendar_day(v: str) -> str:
    date.fromisoformat(v)
    return v


def instant(v: str) -> str:
    d = datetime.fromisoformat(v)
    if abs(d.utcoffset().total_seconds()) > 50400:
        raise ValueError("offset exceeds 14 hours")
    try:
        d.astimezone(UTC)
    except OverflowError as exc:
        raise ValueError("outside UTC range") from exc
    return v


Day = Annotated[str, Field(pattern=r"^\d{4}-\d\d-\d\d$"), AfterValidator(calendar_day)]
Instant = Annotated[
    str,
    Field(pattern=r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{1,6})?(Z|[+-]\d\d:[0-5]\d)$"),
    AfterValidator(instant),
]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Identifier(Model):
    system: System
    value: Text


class Name(Model):
    family: Text
    given: list[Text] = Field(min_length=1)


class Patient(Model):
    resourceType: Literal["Patient"]
    identifier: list[Identifier] = Field(default_factory=list, max_length=1)
    name: list[Name] = Field(min_length=1, max_length=1)
    birthDate: Day
    gender: Literal["male", "female", "other", "unknown"] | None = None

    @model_validator(mode="after")
    def demographics(self) -> Self:
        if date.fromisoformat(self.birthDate) > datetime.now(UTC).date():
            raise ValueError("future birth date")
        if self.identifier and self.identifier[0].system != MRN:
            raise ValueError(f"expected MRN namespace {MRN}")
        return self


def local_url(v: str) -> str:
    if not v.startswith("urn:uuid:") or str(UUID(v[9:])) != v[9:]:
        raise ValueError("expected canonical urn:uuid")
    return v


Local = Annotated[Text, AfterValidator(local_url)]


class Reference(Model):
    reference: Text

    @model_validator(mode="after")
    def patient_or_local(self) -> Self:
        if self.reference.startswith("Patient/"):
            if str(UUID(self.reference[8:])) != self.reference[8:]:
                raise ValueError("expected canonical patient UUID")
        else:
            local_url(self.reference)
        return self


class Participant(Model):
    actor: Reference
    status: Literal["accepted", "declined", "tentative", "needs-action"]


class Appointment(Model):
    resourceType: Literal["Appointment"]
    identifier: list[Identifier] = Field(min_length=1, max_length=1)
    status: Literal["booked", "arrived", "fulfilled", "cancelled", "noshow", "checked-in"]
    start: Instant
    end: Instant
    participant: list[Participant] = Field(min_length=1, max_length=1)

    @model_validator(mode="after")
    def interval(self) -> Self:
        if datetime.fromisoformat(self.end) <= datetime.fromisoformat(self.start):
            raise ValueError("end must follow start")
        return self


class Coding(Model):
    system: System
    code: Text
    display: Text | None = None


class Concept(Model):
    coding: list[Coding] = Field(min_length=1, max_length=1)


class Quantity(Model):
    value: float
    unit: Text
    system: System | None = None
    code: Text | None = None

    @model_validator(mode="after")
    def coded(self) -> Self:
        if self.code and not self.system:
            raise ValueError("coded unit needs system")
        return self


class Observation(Model):
    resourceType: Literal["Observation"]
    identifier: list[Identifier] = Field(min_length=1, max_length=1)
    status: Literal["final", "preliminary", "corrected", "amended"]
    code: Concept
    subject: Reference
    effectiveDateTime: Instant
    valueQuantity: Quantity | None = None
    valueString: Text | None = None

    @model_validator(mode="after")
    def choice(self) -> Self:
        if (self.valueQuantity is None) == (self.valueString is None):
            raise ValueError("expected exactly one value")
        return self


Resource = Annotated[Patient | Appointment | Observation, Field(discriminator="resourceType")]


class Entry(Model):
    fullUrl: Local | None = None
    resource: Resource


class Request(Model):
    method: Literal["POST"]
    url: Literal["Patient", "Appointment", "Observation"]


class TransactionEntry(Entry):
    request: Request

    @model_validator(mode="after")
    def route(self) -> Self:
        if self.request.url != self.resource.resourceType:
            raise ValueError("request.url must match resourceType")
        return self


class Envelope(Model):
    resourceType: Literal["Bundle"]
    type: Literal["transaction"]
    identifier: Identifier
    entry: list[TransactionEntry] = Field(min_length=1, max_length=250)


class Resolution(Model):
    action: Literal["link", "create"]
    patient_id: Text | None = None

    @model_validator(mode="after")
    def target(self) -> Self:
        if (self.action == "link") != (self.patient_id is not None):
            raise ValueError("provide patient_id only for link")
        return self
