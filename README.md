# fhirbridge

A synthetic interface engine for answering a hard integration question: **when two systems send overlapping data, what can safely be written, what must wait, and what must never be overwritten?**

FastAPI accepts a closed FHIR R4 JSON subset and HL7v2 ER7 text. Both paths share validation, identity resolution, immutable observations and a transactional audit trail. PostgreSQL is the default. No external services, credentials or patient data are needed at runtime. This is a portfolio lab, not a clinical system, medical advice tool, or certified FHIR server.

## Run locally

Python 3.11+ (tested on 3.14.8), a POSIX shell, and PostgreSQL. From this directory:

~~~sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[test]'
docker compose up -d --wait db
export DATABASE_URL='postgresql+psycopg://postgres@localhost/bridge'
uvicorn fhirbridge.api:app --host 127.0.0.1 --port 8000
~~~

Compose provides a **disposable local-only** PostgreSQL 17 database with trust authentication on loopback. Do not run this configuration on shared hosts or expose it to a network. Alternatively point DATABASE_URL to an existing empty local PostgreSQL database with permission to create tables. The app creates tables at startup, not migrations. Stop Compose with `docker compose down` when done.

For a file-based smoke test without Docker, skip Compose and set `export DATABASE_URL=sqlite:///./demo.db` before starting Uvicorn. No silent failover: if PostgreSQL is misconfigured, startup fails. Open [Swagger UI](http://127.0.0.1:8000/docs) or [OpenAPI JSON](http://127.0.0.1:8000/openapi.json). Swagger's default assets load from a CDN; curl and the API do not need it.

### Two-minute walkthrough

With the server running and an **empty** database, activate the same environment in another terminal. Run `sh scripts/demo.sh` from this directory. It uses curl and Python, not jq. It compares two receipts, sends ADT twice and ORU once, inspects the pending identity, selects **create** for this synthetic case, then applies a demographic change, checks the timeline and prints the field-level audit. Expected: four events on the original patient, the held result on a separate patient, two HTTP 422 rejections, and `Demo passed.` Use a fresh database for a new walkthrough; resolved receipts are intentionally replayed.

### Try the interface manually

Use these instead of the script, starting with an empty database. POSTing the same bundle twice returns its original receipt, not a second set of rows.

~~~sh
base=http://127.0.0.1:8000
curl -sS "$base/healthz"
curl -sS -H 'Content-Type: application/fhir+json' --data-binary @samples/happy.json "$base/fhir/Bundle"
curl -sS -H 'Content-Type: text/plain' --data-binary @samples/results.hl7 "$base/hl7" | tr '\r' '\n'
curl -sSG "$base/fhir/Patient" --data-urlencode 'identifier=urn:fhirbridge:mrn|SYN-001'
curl -sS "$base/fhir/Appointment?name=Orbit&date=2026-03-18"
p=$(curl -sS "$base/fhir/Patient?identifier=SYN-001" | python -c 'import json,sys;print(json.load(sys.stdin)["entry"][0]["resource"]["id"])')
curl -sS "$base/fhir/Patient/$p"
curl -sS "$base/patients/$p/timeline"
curl -sS "$base/audit?target=$p"
curl -sS -H 'Content-Type: application/json' --data-binary @samples/ambiguous.json "$base/fhir/Bundle"
curl -sS "$base/reviews"
review=$(curl -sS "$base/reviews" | python -c 'import json,sys; print(json.load(sys.stdin)[0]["id"])')
curl -sS -H 'Content-Type: application/json' -d '{"action":"create"}' "$base/reviews/$review/resolve"
curl -sS -H 'Content-Type: application/json' --data-binary @samples/invalid.json "$base/fhir/Bundle"
curl -sS -H 'Content-Type: text/plain' --data-binary @samples/malformed.hl7 "$base/hl7" | tr '\r' '\n'
~~~

To link instead of creating, review the candidates first and send `{"action":"link","patient_id":"<listed UUID>"}` to the same resolution endpoint. Linking applies supplied demographics and adds the incoming MRN as an alias, if present. A stale candidate snapshot or already resolved review returns 409. Rejected resolutions leave the hold intact; a stale link is not automatically retried.

## Architecture

~~~text
 POST /fhir/Bundle or /fhir/{kind}      POST /hl7 (text/plain)
                |                      hl7/ parser -> mapping.py
                +------------+---------------+
                             v
                 models.py : strict Entry[]
                             |
           db.write : lock + receipt lookup
                             |
              service.attempt : SAVEPOINT
                /            |             \
        identity hold    apply entries    failure
        roll back batch  patients first   roll back all
        persist review   resolve refs     indexed errors
        + receipt        audit + keys     or AE / AR
             |           + receipt
             v               |
       resolve -> replay     v
                    COMMIT before success
~~~

- **Boundary:** `api.py` owns HTTP, errors and projections. `hl7/` imports only the standard library; `mapping.py` is the sole ER7-to-resource adapter. `service.py` does not import FastAPI.
- **Persistence:** `resource` stores normalized JSON with patient FK and search columns. `identifier` has a composite primary key (kind, system, value). `receipt` holds fingerprint and response. `review` stores the held batch, candidate snapshots and decisions. `audit` records top-level field deltas and review transitions with source, UTC timestamp, context and old/new value wrappers. No audit on unchanged data. PV1 is provenance, not a fabricated appointment.
- **Atomicity:** validate all wire entries before writes. Resolve Patient entries before dependent resources, regardless of wire order. Local fullUrl references use canonical urn:uuid values; persistent references are Patient/{UUID}. A write-time conflict undoes earlier changes, identifiers, audit and receipt. Errors have zero-based indexes; envelope errors have null index. Validation, reference checks and persistence are successive phases, not a promise to enumerate downstream errors for invalid inputs.
- **Concurrency:** PostgreSQL transaction advisory lock 74829103 or SQLite BEGIN IMMEDIATE serializes writers, including negative identity lookups. Readers are not application-locked. Replays return before mutating tables. This deliberately favors correctness over throughput and assumes every writer uses this service.
- **Review:** a savepoint permits durable receipt, review and review audit without committing any resources. Resolutions reapply the entire batch under the lock. Deterministic IDs keep intra-batch candidates stable. Several ambiguous patients can yield sequential holds. A later conflict can still reject resolution; there is no automatic reconciliation worker.
- **Replay scope:** a bundle uses identifier.system + value, ER7 uses MSH-3.1 + MSH-4.1 + MSH-10, and direct POST accepts optional Idempotency-Key shared across kinds. Payloads are fingerprinted after model parsing for JSON or newline normalization for ER7. Same key and different content returns 409. Failed submissions do not reserve keys. Resolved holds replay the updated receipt. ACK envelope timestamps and IDs are fresh even on replay.

### Decision policy

1. Exact MRN wins. One shared synthetic MRN namespace, `urn:fhirbridge:mrn`. Unknown explicit HL7 authorities or identifier types are rejected.
2. Otherwise block on equal DOB. Score +50 for DOB, +30 for family, +20 for all given names joined; NFKC, casefold and collapse whitespace. Keep scores >=70. No candidate creates a patient.
3. Only a single 100-point candidate without competing MRNs links automatically. Any weaker candidate, multiple candidates (even if one scores 100), or different known MRNs requires review. Example: Aster Orbit vs Astra Orbit, same DOB, scores 80.
4. Non-clinical fields follow **last accepted write**, not producer time. Omitted patient fields survive. Appointment patient cannot change. Observations are append-only through the service: identical identifier and payload is unchanged, altered content or reassignment returns 409. Submit corrections under new identifiers. No automatic clinical reconciliation or supersession.

## Wire contracts

| Input | Internal / R4 destination | Profile rule |
|---|---|---|
| Patient | name, birthDate, gender, identifier | One name with family and at least one given; valid nonfuture YYYY-MM-DD; optional single MRN on input; output can have aliases |
| Appointment | participant[0].actor, start, end, status | One patient participant with status, one identifier, end strictly after start |
| Observation | subject, code.coding, effectiveDateTime, status | One identifier, one coding, exactly one valueQuantity with unit or valueString |
| Bundle | transaction containing POST entries | One identifier; 1 to 250 entries; request.url equals resourceType; unique local fullUrl when supplied |
| MSH-9, -10, -12 | routing, receipt, ACK correlation | ADT^A01, ADT^A08, ORU^R01; version field 2.3, 2.4, 2.5 or 2.5.1 |
| PID-3.1, -5.1/.2, -7, -8 | MRN, family/given, birthDate, gender | First repetition; authority DEMO or blank, type MR or blank; YYYYMMDD; F/M/O/U when sent |
| PV1-2, -3.1, -19.1 | patient class, location, visit in audit context | Optional; recorded when a resource changes or a review opens |
| OBX-3.1/.2/.3 | code, display, system | LN and SCT mapped to URI strings; other systems must be URI-shaped |
| OBX-2, -5, -6, -11 | valueQuantity or valueString, unit, status | NM (unit required), ST or TX; no repeated values; F/P/C |
| OBX-14 or MSH-7 | effectiveDateTime | YYYYMMDDhhmmss with numeric ±hhmm offset; message time fallback |
| Sender + control + OBX position | Observation.identifier | Stable per message, not a cross-message lab accession |

FHIR timestamps require seconds and Z or an explicit offset up to ±14:00, with optional 1 to 6 fractional digits. Unknown properties and numeric code systems are rejected. Optional nulls are treated as absent. The parser accepts CR, LF and CRLF, reads MSH delimiters, splits before decoding F/S/R/E/T escapes, and tolerates EVN or ORC/OBR in their supported contexts. One PID per message. ORU requires at least one OBX.

| Route | Behavior |
|---|---|
| POST /fhir/{kind}, /fhir/Bundle | 200 committed report; 202 pending; 409 conflict; 422 indexed issues. Direct creates take resource bodies without server id. |
| GET /fhir/{kind}/{id}, /fhir/{kind} | Read or search Patient, Appointment, Observation. identifier=value or system\|value, name=normalized patient substring, date=local birth/start/effective day. Filters combine with AND. |
| POST /hl7 | Raw text/plain. AA 200 committed or AA 202 durably queued with X-Review-ID. AE/AR for errors with MSA-2 control ID when recoverable and ERR-3 code. |
| GET /patients/{id}/timeline | Patient plus appointments and observations in instant order, ID tie-breaker |
| GET /reviews, POST /reviews/{id}/resolve | state=open (default) or resolved; choose link or create |
| GET /audit, GET /healthz | Filter changes by target UUID and/or source (bundle, direct, hl7, review); health runs SELECT 1 |

Search, audit and review lists support limit (1 to 500, default 100) and offset. ACK error codes used here: 100 sequence, 101 missing field, 102 datatype, 103 unsupported code, 200 unsupported event, 203 version, 204 unresolved key, 205 duplicate/conflict, 207 storage failure. Inspect MSA-1, not just HTTP status.

### Sample catalog

- `happy.json` creates a linked patient, appointment and result. Resend the same file for bundle replay.
- `admit.hl7` and `resend.hl7` are deliberately identical. `results.hl7` adds numeric and escaped text results. `update.hl7` changes the family name using an escaped delimiter.
- `ambiguous.json` expects the original Orbit demographics; submit after happy and before update. `invalid.json` fails at indexes 1 and 2. `malformed.hl7` puts text in a numeric OBX.

## Tests

~~~sh
ruff check .
ruff format --check .
unset TEST_DATABASE_URL
python -m pytest -q
export TEST_DATABASE_URL='postgresql+psycopg://postgres@localhost/bridge'
python -m pytest -q
~~~

Default tests use a real temporary SQLite file per API test. PostgreSQL tests create a random schema per API test and drop only that schema with CASCADE afterward. Use a disposable database with schema privileges. No mocks for database writes. See [Verification](VERIFICATION.md) for the sandbox run log.

## Limits and privacy

- **Synthetic only.** All fixtures are invented. Do not send PHI. No authentication, tenant boundaries or transport security. Resource payloads, review snapshots and audit before/after values are sensitive by design. Search parameters can appear in access logs. No communication with healthcare systems.
- **Production HIPAA work:** conduct a risk assessment, scope applicable BAAs with vendors, implement user/service authentication, least-privilege authorization and tenant isolation, encryption in transit and at rest with key rotation, minimum-necessary logging, tamper-resistant access/change auditing with approved retention and disposal, encrypted recoverable backups, incident response and ongoing controls testing. This project makes no compliance claim.
- **Deliberately incomplete:** no terminology server, code membership checks, full FHIR conformance, OperationOutcome, transaction-response Bundle, general references, version history, MLLP, enhanced ACK negotiation, full HL7 repetitions or encounter model. Numeric quantities use floating point. No migrations, outbox, durable retry scheduler, load testing or DB-level immutability enforcement. A changed control ID creates new OBX identities. The DOB blocking rule can miss a true match with a mistyped DOB, and an exact demographic match is not proof of identity.

## Interview talking points

- **Why a savepoint?** Show a review that survives while earlier patient and result writes disappear, then explain how resolution replays the original batch.
- **Why two kinds of duplication?** Transport replay prevents repeated side effects. MRN and business identifiers reconcile distinct messages. Neither replaces the other.
- **Why not update a corrected lab?** Demonstrate the late-conflict test. A production extension would add explicit revision lineage and provenance rather than rewriting a historical measurement.
- **How would this scale?** Replace the global lock with consistently ordered identity and receipt locks plus retryable isolation, benchmark hot keys and add a transactional outbox. Preserve the concurrent replay and ambiguous-match tests as invariants.
