import json
import os
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from fhirbridge.api import create_app

SAMPLES = Path(__file__).resolve().parents[1] / "samples"


@pytest.fixture
def sample():
    def load(name: str):
        raw = (SAMPLES / name).read_text()
        return json.loads(raw) if name.endswith(".json") else raw

    return load


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        db = tmp_path / "test.db"
        with TestClient(create_app(f"sqlite:///{db}")) as c:
            assert db.is_file()
            yield c
        return
    admin = create_engine(url)
    assert admin.dialect.name == "postgresql"
    schema = "case_" + uuid4().hex
    with admin.begin() as conn:
        conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
    try:
        isolated = make_url(url).update_query_dict({"options": f"-csearch_path={schema}"})
        with TestClient(create_app(isolated.render_as_string(hide_password=False))) as c:
            yield c
    finally:
        with admin.begin() as conn:
            conn.exec_driver_sql(f"DROP SCHEMA {schema} CASCADE")
        admin.dispose()
