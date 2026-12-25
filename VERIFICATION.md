# Verification | fhirbridge

Sandbox: Linux x86_64, CPython 3.14.8. No preinstalled PostgreSQL server or Docker CLI. The optional pgserver Python package had no cp314 wheel, so I used the executable binaries from @embedded-postgres/linux-x64 (package 19.0.0-beta.20; postgres --version reported PostgreSQL 19.0). This was a real database process, not a mock or compatible emulator. Trust auth was limited to a temporary Unix socket with TCP disabled. The package is not an application dependency.

## Sandbox setup

Commands from the workspace parent, followed by commands inside the project:

~~~sh
npm install --prefix /tmp/pg @embedded-postgres/linux-x64
B=/tmp/pg/node_modules/@embedded-postgres/linux-x64/native/bin
$B/initdb -D /tmp/bridge-data -A trust -E UTF8 --locale=C
$B/pg_ctl -D /tmp/bridge-data -l /tmp/bridge.log -o "-k /tmp -h '' -p 55432" start
cd fhirbridge
uv venv /tmp/bridge-clean
source /tmp/bridge-clean/bin/activate
uv pip install -e '.[test]'
~~~

Clean editable install succeeded. Development iterations included a 42-test suite on both engines; the final suite added four tests. Ruff import and formatting findings were corrected before the final checks.

## Final verification commands and output

~~~sh
ruff check .
ruff format --check .
unset TEST_DATABASE_URL
python -m pytest -q
python -m pytest -q
export TEST_DATABASE_URL='postgresql+psycopg:///postgres?host=/tmp&port=55432'
python -m pytest -q
python -m pytest -q
~~~

| Check | Result |
|---|---|
| Ruff lint | All checks passed! |
| Ruff format | 11 files already formatted |
| SQLite file, pass 1 | 46 passed in 0.97s |
| SQLite file, pass 2 | 46 passed in 1.03s |
| PostgreSQL, pass 1 | 46 passed in 1.44s |
| PostgreSQL, pass 2 | 46 passed in 1.59s |

46 distinct tests per pass: 12 parser/mapping cases, 19 validation cases, 15 API integration cases. API cases use a fresh DB file or PostgreSQL schema. Replay tests compare all persisted table contents. Concurrent requests exercise six deliveries using four workers. No failures or skips in the final runs.

## Live HTTP smoke test

In the activated clean environment, from the project root:

~~~sh
export DATABASE_URL='postgresql+psycopg:///postgres?host=/tmp&port=55432'
uvicorn fhirbridge.api:app --host 127.0.0.1 --port 8000
~~~

In a second shell from the same folder:

~~~sh
source /tmp/bridge-clean/bin/activate
sh scripts/demo.sh
~~~

Exit 0, Demo passed. Health reported postgresql. Both bundle receipts matched, ADT and ORU returned AA, the ambiguous batch was pending at index 0, and the create decision released it. The original patient's timeline contained one appointment and three observations. Audit showed the family name change from Orbit to Orbit|Demo. Both invalid fixtures returned 422.

## Scope

Not run: Docker Compose / PostgreSQL 17, the standard pip alternative to uv, other Python versions, visual Swagger UI checks, independent FHIR or HL7 conformance testing, benchmarks or production security assessments. The OpenAPI JSON was checked through TestClient. No GitHub push, external patient systems, credentials, paid APIs or real patient data.
