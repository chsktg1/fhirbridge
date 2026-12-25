#!/bin/sh
# Run from the project root against a fresh synthetic-only local database.
set -eu
base=http://127.0.0.1:8000
bundle() {
    curl -fsS -H 'Content-Type: application/fhir+json' --data-binary "@samples/$1.json" "$base/fhir/Bundle"
}
hl7() {
    curl -fsS -H 'Content-Type: text/plain' --data-binary "@samples/$1.hl7" "$base/hl7" | tr '\r' '\n'
}
curl -fsS "$base/healthz"
printf '\nSubmit the bundle twice. The second response is a receipt replay.\n'
first=$(bundle happy)
second=$(bundle happy)
test "$first" = "$second"
printf '%s\n' "$first"
patient=$(printf '%s' "$first" | python -c 'import sys,json; print(json.load(sys.stdin)["entries"][0]["location"].split("/")[1])')
printf 'Cross-format ingest and duplicate ADT\n'
hl7 admit
hl7 resend
hl7 results
printf 'Hold the ambiguous submission, then deliberately create a separate patient\n'
hold=$(bundle ambiguous)
printf '%s\n' "$hold"
review=$(printf '%s' "$hold" | python -c 'import sys,json; print(json.load(sys.stdin)["review_id"])')
curl -fsS "$base/reviews" | python -m json.tool
curl -fsS -H 'Content-Type: application/json' -d '{"action":"create"}' "$base/reviews/$review/resolve"
printf '\nUpdate original patient and inspect timeline\n'
hl7 update
curl -fsS "$base/patients/$patient/timeline" | python -c '
import json,sys
data=json.load(sys.stdin)
events=data["events"]
assert data["patient"]["name"][0]["family"]=="Orbit|Demo"
assert [r["resourceType"] for r in events]==["Appointment"]+["Observation"]*3
print("Original patient:", len(events), "events; escaped family name decoded.")
'
curl -fsS "$base/audit?target=$patient&source=hl7" | python -m json.tool
printf 'Expected rejections\n'
for item in "fhir/Bundle invalid.json application/json" "hl7 malformed.hl7 text/plain"; do
    set -- $item
    status=$(curl -sS -o /dev/null -w '%{http_code}' -H "Content-Type: $3" --data-binary "@samples/$2" "$base/$1")
    printf '%s: %s\n' "$2" "$status"
    test "$status" = 422
done
printf 'Demo passed.\n'
