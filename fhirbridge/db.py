"""Storage and the serialized write boundary."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import JSON, ForeignKey, create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column


def uid() -> str:
    return str(uuid4())


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


class Base(DeclarativeBase):
    pass


class Record(Base):
    __tablename__ = "resource"
    id: Mapped[str] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(index=True)
    patient: Mapped[str | None] = mapped_column(ForeignKey("resource.id"), index=True)
    day: Mapped[str] = mapped_column(index=True)
    name: Mapped[str | None] = mapped_column(index=True)
    body: Mapped[dict] = mapped_column(JSON)


class Key(Base):
    __tablename__ = "identifier"
    kind: Mapped[str] = mapped_column(primary_key=True)
    system: Mapped[str] = mapped_column(primary_key=True)
    value: Mapped[str] = mapped_column(primary_key=True)
    target: Mapped[str] = mapped_column(ForeignKey("resource.id"), index=True)


class Audit(Base):
    __tablename__ = "audit"
    sequence: Mapped[int] = mapped_column(primary_key=True)
    timestamp: Mapped[str] = mapped_column(default=now)
    source: Mapped[str] = mapped_column(index=True)
    target: Mapped[str] = mapped_column(index=True)
    field: Mapped[str]
    old: Mapped[dict | None] = mapped_column(JSON)
    new: Mapped[dict | None] = mapped_column(JSON)
    context: Mapped[dict] = mapped_column(JSON)


class Receipt(Base):
    __tablename__ = "receipt"
    id: Mapped[str] = mapped_column(primary_key=True)
    fingerprint: Mapped[str]
    response: Mapped[dict] = mapped_column(JSON)


class Review(Base):
    __tablename__ = "review"
    id: Mapped[str] = mapped_column(primary_key=True, default=uid)
    created: Mapped[str] = mapped_column(default=now)
    state: Mapped[str] = mapped_column(index=True)
    source: Mapped[str]
    receipt: Mapped[str]
    context: Mapped[dict] = mapped_column(JSON)
    entries: Mapped[list] = mapped_column(JSON)
    choices: Mapped[dict] = mapped_column(JSON)
    position: Mapped[int]
    candidates: Mapped[list] = mapped_column(JSON)


def database(url: str) -> Engine:
    engine = create_engine(url, pool_pre_ping=True)
    if engine.dialect.name == "sqlite":

        @event.listens_for(engine, "connect")
        def configure(conn, _) -> None:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=15000")

    return engine


@contextmanager
def write(engine: Engine) -> Iterator[Session]:
    with Session(engine) as session, session.begin():
        # Also protects negative lookups (no identity found yet).
        if engine.dialect.name == "postgresql":
            session.execute(text("SELECT pg_advisory_xact_lock(74829103)"))
        else:
            session.execute(text("BEGIN IMMEDIATE"))
        yield session
