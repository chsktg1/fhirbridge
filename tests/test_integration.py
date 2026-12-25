from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from sqlalchemy import select

from fhirbridge.db import Base


def snapshot(client):
    with client.app.state.engine.connect() as conn:
        return {
            t.name: sorted(map(repr, conn.execute(select(t)).all()))
            for t in Base.metadata.sorted_tables
        }


def send(client, raw):
    return client.post("/hl7", content=raw, headers={"content-type": "text/plain"})


def search(client, kind="Patient", **params):
    res = client.get("/fhir/" + kind, params=params)
    assert res.status_code == 200, res.text
    return [item["resource"] for item in res.json()["entry"]]


def post(client, tx, expected=200):
    response = client.post("/fhir/Bundle", json=tx)
    assert response.status_code == expected, response.text
    return response.json()


def test_workflow(client, sample):
    assert client.get("/healthz").json()["status"] == "ok"
    assert "TransactionEntry" in client.get("/openapi.json").json()["components"]["schemas"]
    tx = sample("happy.json")
    tx["entry"].reverse()
    result = post(client, tx)
    assert [e["index"] for e in result["entries"]] == [0, 1, 2]
    state = snapshot(client)
    assert post(client, tx) == result
    assert snapshot(client) == state
    p = search(
        client, name="ORBit", date="1991-04-12", identifier="urn:fhirbridge:mrn|SYN-001"
    )[0]
    assert client.get("/fhir/Patient/" + p["id"]).json() == p
    assert not search(client, date="1991-04-11")
    for kind in ("Appointment", "Observation"):
        row = search(client, kind, name="aster", date="2026-03-18")[0]
        assert search(client, kind, identifier=row["identifier"][0]["value"]) == [row]
        assert client.get("/fhir/" + kind + "/" + row["id"]).json() == row
    timeline = client.get("/patients/" + p["id"] + "/timeline").json()
    assert [r["resourceType"] for r in timeline["events"]] == ["Appointment", "Observation"]
    tx["entry"][2]["resource"]["gender"] = "other"
    post(client, tx, 409)
    assert snapshot(client) == state


def test_atomic_validation(client, sample):
    state = snapshot(client)
    result = post(client, sample("invalid.json"), 422)
    assert {i["index"] for i in result["issues"]} == {1, 2}
    assert snapshot(client) == state


def test_late_conflict_rolls_back(client, sample):
    tx = sample("happy.json")
    post(client, tx)
    state = snapshot(client)
    tx["identifier"]["value"] = "retry"
    tx["entry"][0]["resource"]["gender"] = "other"
    tx["entry"][1]["resource"]["status"] = "arrived"
    tx["entry"][2]["resource"]["valueQuantity"]["value"] = 99
    assert post(client, tx, 409)["issues"][0]["index"] == 2
    assert snapshot(client) == state
    tx["entry"][2]["resource"]["identifier"][0]["value"] = "revision"
    post(client, tx)
    assert len(search(client, "Observation")) == 2
    assert search(client, "Appointment")[0]["status"] == "arrived"
    assert any(
        a["field"] == "status"
        and a["old"] == {"value": "booked"}
        and a["new"] == {"value": "arrived"}
        for a in client.get("/audit").json()
    )


def test_missing_target(client, sample):
    tx = sample("happy.json")
    tx["entry"][2]["resource"]["subject"]["reference"] = "Patient/" + str(uuid4())
    post(client, tx, 422)
    assert not any(snapshot(client).values())


def test_hl7_replay_and_update(client, sample):
    assert "MSA|AA|SYN-A01" in send(client, sample("admit.hl7")).text
    before = snapshot(client)
    assert "MSA|AA" in send(client, sample("resend.hl7").replace("\n", "\r")).text
    assert snapshot(client) == before
    collision = send(client, sample("admit.hl7").replace("Orbit", "Other"))
    assert collision.status_code == 409 and "205^" in collision.text
    assert snapshot(client) == before
    assert send(client, sample("results.hl7")).status_code == 200
    assert len(search(client, "Observation")) == 2
    assert send(client, sample("update.hl7")).status_code == 200
    assert len(search(client)) == 1
    patient = search(client, identifier="SYN-001")[0]
    assert patient["name"][0]["family"] == "Orbit|Demo"
    audit = client.get("/audit", params={"target": patient["id"], "source": "hl7"}).json()
    assert audit[0]["context"]["visit"] == "VIS-1"
    assert audit[-1]["old"]["value"][0]["family"] == "Orbit"
    assert audit[-1]["timestamp"] and audit[-1]["new"]["value"] == patient["name"]


def test_nak(client, sample):
    r = send(client, sample("malformed.hl7"))
    assert r.status_code == 422 and "MSA|AE|SYN-BAD" in r.text and "102^" in r.text
    assert "MSA|AR" in send(client, "not hl7").text
    assert not any(snapshot(client).values())


def test_pending_and_resolution(client, sample):
    post(client, sample("happy.json"))
    tx = sample("ambiguous.json")
    held = post(client, tx, 202)
    before = snapshot(client)
    assert post(client, tx, 202) == held and snapshot(client) == before
    assert len(search(client, "Observation")) == 1
    review = client.get("/reviews").json()[0]
    assert review["candidates"][0]["score"] == 80
    url = "/reviews/" + review["id"] + "/resolve"
    assert client.post(url, json={"action": "link", "patient_id": "invalid"}).status_code == 422
    choice = {"action": "link", "patient_id": review["candidates"][0]["patient_id"]}
    result = client.post(url, json=choice)
    assert result.status_code == 200
    assert client.post(url, json=choice).status_code == 409
    assert not client.get("/reviews").json()
    assert len(search(client)) == 1 and len(search(client, "Observation")) == 2
    after = snapshot(client)
    assert post(client, tx) == result.json() and snapshot(client) == after


def test_multiple_matches_and_mrn_priority(client, sample):
    p = sample("happy.json")["entry"][0]["resource"]
    path = "/fhir/Patient"
    assert client.post(path, json=p).status_code == 200
    p["identifier"][0]["value"] = "twin"
    hold = client.post(path, json=p)
    assert hold.status_code == 202
    assert (
        client.post(
            "/reviews/" + hold.json()["review_id"] + "/resolve", json={"action": "create"}
        ).status_code
        == 200
    )
    assert len(search(client)) == 2
    assert client.post(path, json=p).status_code == 200
    del p["identifier"]
    assert client.post(path, json=p).status_code == 202
    assert len(client.get("/reviews").json()[0]["candidates"]) == 2


def test_hl7_queue(client, sample):
    post(client, sample("happy.json"))
    raw = sample("results.hl7").replace("SYN-001", "").replace("Aster", "Astra")
    held = send(client, raw)
    assert held.status_code == 202 and "MSA|AA" in held.text
    assert len(search(client, "Observation")) == 1
    assert (
        client.post(
            "/reviews/" + held.headers["x-review-id"] + "/resolve", json={"action": "create"}
        ).status_code
        == 200
    )
    assert len(search(client)) == 2 and len(search(client, "Observation")) == 3


def test_unique_demographic_match_and_direct_create(client, sample):
    post(client, sample("happy.json"))
    p = sample("happy.json")["entry"][0]["resource"]
    del p["identifier"]
    p["name"][0]["given"] = ["ASTER"]
    headers = {"Idempotency-Key": "one"}
    assert client.post("/fhir/Patient", json=p, headers=headers).status_code == 200
    state = snapshot(client)
    assert client.post("/fhir/Patient", json=p, headers=headers).status_code == 200
    assert snapshot(client) == state
    assert len(search(client)) == 1
    pid = search(client)[0]["id"]
    _, a, o = [e["resource"] for e in sample("happy.json")["entry"]]
    a["participant"][0]["actor"]["reference"] = o["subject"]["reference"] = "Patient/" + pid
    for row in [a, o]:
        row["identifier"][0]["value"] = "extra"
        assert client.post("/fhir/" + row["resourceType"], json=row).status_code == 200
        assert len(search(client, row["resourceType"])) == 2


def test_concurrent_replay(client, sample):
    tx = sample("happy.json")
    with ThreadPoolExecutor(max_workers=4) as pool:
        replies = list(pool.map(lambda _: post(client, tx), range(6)))
    assert all(r == replies[0] for r in replies)
    assert len(snapshot(client)["receipt"]) == 1
    assert len(search(client)) == 1 and len(search(client, "Observation")) == 1


def test_in_batch_twins_rollback_and_replay(client, sample):
    tx = sample("happy.json")
    twin = sample("happy.json")["entry"][0]
    twin["resource"]["identifier"][0]["value"] = "SYN-002"
    twin["fullUrl"] = uuid4().urn
    tx["entry"].append(twin)
    hold = post(client, tx, 202)
    assert hold["index"] == 3
    state = snapshot(client)
    assert not state["resource"] and not state["identifier"]
    assert len(state["audit"]) == 1
    review = client.get("/reviews").json()[0]
    target = review["candidates"][0]["patient_id"]
    response = client.post(
        "/reviews/" + hold["review_id"] + "/resolve",
        json={"action": "link", "patient_id": target},
    )
    assert response.status_code == 200
    assert search(client, identifier="SYN-002")[0]["id"] == target
    assert search(client, identifier="SYN-001")[0]["id"] == target
    assert len(search(client)) == 1
    assert len(search(client, "Observation")) == 1


def test_stale_decision_does_not_overwrite(client, sample):
    post(client, sample("happy.json"))
    hold = post(client, sample("ambiguous.json"), 202)
    patient = search(client)[0]
    assert send(client, sample("update.hl7")).status_code == 200
    before = snapshot(client)
    res = client.post(
        "/reviews/" + hold["review_id"] + "/resolve",
        json={"action": "link", "patient_id": patient["id"]},
    )
    assert res.status_code == 409
    assert snapshot(client) == before


def test_reject_untrusted_mrn_authority_and_empty_body(client, sample):
    response = send(client, sample("admit.hl7").replace("DEMO^MR", "OTHER^MR"))
    assert response.status_code == 422 and "103^" in response.text
    assert "MSA|AR" in send(client, "").text
    assert not any(snapshot(client).values())


def test_reassignment_rejected(client, sample):
    tx = sample("happy.json")
    post(client, tx)
    tx["identifier"]["value"] = "new"
    p = tx["entry"][0]["resource"]
    p["identifier"][0]["value"] = "other"
    p["birthDate"] = "2000-01-01"
    before = snapshot(client)
    issues = post(client, tx, 409)["issues"]
    assert [i["index"] for i in issues] == [1, 2]
    assert snapshot(client) == before
