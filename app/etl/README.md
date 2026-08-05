# NSOPW ETL

The ZIP ETL reads ZIP codes from `api.zipcodes`, queries the NSOPW endpoint in batches, and stores the returned offenders in `api.offeders`.

The detail ETL reads `api.offeders.offender_uri`, downloads each source profile page, and stores raw HTML plus basic page metadata for later jurisdiction-specific parsers.

## Script

```text
app/etl/nsopw_zip_etl.py
app/etl/nsopw_offender_detail_etl.py
app/etl/courtlistener_cases.py
```

## Dependencies

The ETL has its own dependency file:

```text
app/etl/requirements.txt
```

Install them with:

```bash
cd /Users/juanjose/Desktop/backend/DataFlow
source .venv/bin/activate
pip install -r app/etl/requirements.txt
```

## Recommended Command

```bash
cd /Users/juanjose/Desktop/backend/DataFlow
source .venv/bin/activate
python -m app.etl.nsopw_zip_etl --all --batch-size 5 --delay-seconds 10 --timeout-seconds 300
```

## CourtListener / RECAP hotel case search

Use this helper to search CourtListener dockets and print the fields needed for
hotel trafficking case research:

- `dateFiled`
- `district`
- `districtCode`
- `caseNumber`
- `cause`
- `dateFinished`
- `possibleDefendants`
- `parties`
- `url`

`possibleDefendants` is a best-effort field. It uses the defendant side of the
case name, such as the text after `v.`, plus parties that look hotel-related.
Keep `parties` for review because CourtListener can mix plaintiffs and defendants
in the same list.

```bash
export COURTLISTENER_TOKEN="your_token_here"

python -m app.etl.courtlistener_cases \
  --query 'hotel trafficking' \
  --type r \
  --limit 20
```

More targeted examples:

```bash
python -m app.etl.courtlistener_cases --query 'TVPRA hotel motel' --type r --limit 20
python -m app.etl.courtlistener_cases --query '"Red Roof" "human trafficking"' --type r --limit 20
python -m app.etl.courtlistener_cases --query '"18 U.S.C. 1595" hotel' --type r --limit 20
```

Search from the penal code reference workbook:

```bash
python -m app.etl.courtlistener_cases \
  --code-sections-xlsx /Users/juanjose/Downloads/commercial_sex_trafficking_penal_code_reference.xlsx \
  --type r \
  --limit-per-query 10 \
  --max-queries 25 \
  --delay-seconds 5
```

Preview generated queries without calling CourtListener:

```bash
python -m app.etl.courtlistener_cases \
  --code-sections-xlsx /Users/juanjose/Downloads/commercial_sex_trafficking_penal_code_reference.xlsx \
  --print-queries-only \
  --max-queries 20
```

Workbook mode reads `Code Section` values from the `State Statutes` and
`Federal - 18 USC 1591` sheets. It keeps the highest-signal categories
(`SEX_TRAFFICKING`, `CSEC`, `COMPELLING_PROSTITUTION`,
`PROMOTING_PROSTITUTION`, and `BROTHEL`) and adds federal civil TVPRA searches
for `18 U.S.C. § 1595` and `TVPRA`.

Generated searches intentionally use stricter phrases such as
`"hotel trafficking"`, `"motel trafficking"`, `"sex trafficking"`,
`"human trafficking"`, and `"TVPRA"`. This avoids noisy matches from broad terms
such as `inn` or `resort` by themselves.

Each result includes:

- `matchedCodeSection`
- `matchedJurisdiction`
- `matchedStateAbbrev`
- `matchedCategory`
- `matchedVictimType`
- `matchedStatuteTitle`
- `queryUsed`
- `reviewStatus`
- `matchedCodeSections`
- `queriesUsed`

Use `matchedCodeSections` and `queriesUsed` to audit why a case was included
after duplicate results are merged.

Use `reviewStatus` as a first-pass quality signal:

- `likely_relevant`: cause/text and possible defendants look related to hotel trafficking.
- `needs_review`: result matched a query but may be unrelated and should be checked manually.

To fetch real defendants from the PACER parties endpoint, add `--include-parties`.
This calls `/api/rest/v4/parties/?docket=<id>&filter_nested_results=True` for each
docket and adds:

- `defendants`: parties whose role is `Defendant`.
- `hotelDefendants`: defendants whose names look hotel-related.

Because this adds one or more API calls per case, use slower delays:

```bash
python -m app.etl.courtlistener_cases \
  --query '"hotel" "TVPRA"' \
  --type r \
  --limit 10 \
  --include-parties \
  --delay-seconds 10 \
  --max-retries 5 \
  --retry-backoff-seconds 90
```

Save reviewed output to a JSON file before importing to Postgres:

```bash
mkdir -p data/courtlistener

python -m app.etl.courtlistener_cases \
  --query '"hotel" "TVPRA"' \
  --type r \
  --limit 25 \
  --include-parties \
  --delay-seconds 10 \
  --max-retries 5 \
  --retry-backoff-seconds 90 \
  --output-json data/courtlistener/hotel_tvpra_cases.json
```

These JSON records map to:

- `api.hotel_trafficking_cases`
- `api.hotel_trafficking_defendants`
- `api.hotel_trafficking_case_matches`

Import a saved JSON file into Postgres:

```bash
export DATABASE_URL="postgresql://postgres:postgres@localhost:5433/app_db"

python -m app.etl.courtlistener_cases \
  --import-json data/courtlistener/hotel_tvpra_cases.json
```

Or save a fresh search directly to Postgres:

```bash
python -m app.etl.courtlistener_cases \
  --query '"hotel" "TVPRA"' \
  --type r \
  --limit 10 \
  --include-parties \
  --delay-seconds 10 \
  --save-to-db
```

If CourtListener returns `429 Too Many Requests`, the helper will retry with a
wait. Use a slower delay for larger runs:

```bash
python -m app.etl.courtlistener_cases \
  --code-sections-xlsx /Users/juanjose/Downloads/commercial_sex_trafficking_penal_code_reference.xlsx \
  --type r \
  --limit-per-query 2 \
  --max-queries 10 \
  --delay-seconds 10 \
  --max-retries 5 \
  --retry-backoff-seconds 90
```

After offenders exist in the database, fetch detail pages:

```bash
python -m app.etl.nsopw_offender_detail_etl --limit 50 --delay-seconds 10 --timeout-seconds 60
```

## What It Does

1. Reads the current cursor from `api.process_number."on"`.
2. Finds pending ZIP codes in `api.zipcodes` using `id > cursor`.
3. Groups ZIP codes into batches, usually 5 at a time.
4. Sends each batch to the NSOPW endpoint.
5. Stores all returned offenders in `api.offeders`.
6. Updates `api.process_number."on"` with the last processed `zipcode_id`.
7. Writes per-batch progress to `api.nsopw_zip_etl_progress`.
8. Waits `--delay-seconds` before the next real API request.

## Detail ETL

The detail ETL is intentionally separate from ZIP ingestion. It:

1. Selects offenders with `offender_uri` and no `profile_fetched_at`.
2. Downloads the detail page slowly using `--delay-seconds`.
3. Stores the raw HTML in `profile_raw_html`.
4. Stores generic metadata in `profile_payload`, including final URL, domain, status code, title, and meta tags.
5. For Texas, stores parsed rapsheet XML in `profile_payload.texas_rapsheet`; `offenses` is required for the row to be considered fetched.
6. Marks consent/CAPTCHA redirects in `profile_fetch_status = 'conditions_of_use'`.
7. Marks failures in `profile_fetch_status = 'failed'` and `profile_fetch_error`.

Useful commands:

```bash
python -m app.etl.nsopw_offender_detail_etl --limit 50 --delay-seconds 10
python -m app.etl.nsopw_offender_detail_etl --all --delay-seconds 20 --timeout-seconds 60
python -m app.etl.nsopw_offender_detail_etl --limit 10 --include-domain sor.dps.texas.gov
python -m app.etl.nsopw_offender_detail_etl --limit 30 --include-domain sor.dps.texas.gov --include-fetched
python -m app.etl.nsopw_offender_detail_etl --limit 25 --retry-failed
python -m app.etl.nsopw_offender_detail_etl --limit 200 --exclude-domain sor.cjis.pr.gov
python -m app.etl.nsopw_offender_detail_etl --limit 5 --dry-run
```

Probe states/domains without saving anything:

```bash
python -m app.etl.nsopw_offender_detail_etl --probe-only --limit 50 --sample-per-domain 3 --delay-seconds 2 --connect-timeout-seconds 5 --timeout-seconds 10 --max-retries 0
python -m app.etl.nsopw_offender_detail_etl --probe-only --limit 5 --sample-per-domain 1 --include-domain sor.dps.texas.gov --delay-seconds 0 --max-retries 0
```

Parse already downloaded HTML without calling remote sites again:

```bash
python -m app.etl.nsopw_offender_detail_etl --parse-stored --include-domain coms.doc.state.mn.us --limit 200
python -m app.etl.nsopw_offender_detail_etl --parse-stored --include-domain coms.doc.state.mn.us --limit 200 --reparse-stored
```

Monitor progress:

```bash
docker exec postgres-db psql -U postgres -d app_db -c "select profile_fetch_status, count(*) from api.offeders group by profile_fetch_status order by profile_fetch_status;"
```

## Resume Behavior

The process is resumable. If it stops, run the same command again:

```bash
python -m app.etl.nsopw_zip_etl --all --batch-size 5 --delay-seconds 10 --timeout-seconds 300
```

The ETL continues from the value stored in:

```sql
select * from api.process_number;
```

## Restart From Zero

```bash
docker exec postgres-db psql -U postgres -d app_db -c "update api.process_number set \"on\" = '0';"
```

## Monitoring

Check the current cursor:

```bash
docker exec postgres-db psql -U postgres -d app_db -c 'select * from api.process_number;'
```

Check ZIP ETL batch status:

```bash
docker exec postgres-db psql -U postgres -d app_db -c "select status, count(*) from api.nsopw_zip_etl_progress group by status order by status;"
```

View recent failed or skipped ZIP batches:

```bash
docker exec postgres-db psql -U postgres -d app_db -c "select first_zipcode_id, last_zipcode_id, first_zip, last_zip, status, error_message, updated_at from api.nsopw_zip_etl_progress where status in ('failed', 'skipped', 'split') order by updated_at desc limit 20;"
```

Export the progress table to CSV:

```bash
python -m app.etl.nsopw_zip_etl \
  --progress-report-csv data/nsopw/zip-etl-progress.csv
```

Export only batches that need review:

```bash
python -m app.etl.nsopw_zip_etl \
  --progress-report-csv data/nsopw/zip-etl-review.csv \
  --progress-status failed \
  --progress-status skipped \
  --progress-status split
```

Export the consolidated offender master CSV:

```bash
python -m app.etl.nsopw_zip_etl \
  --offenders-export-csv data/nsopw/offenders-master.csv
```

Count stored offenders:

```bash
docker exec postgres-db psql -U postgres -d app_db -c 'select count(*) from api.offeders;'
```

View latest records:

```bash
docker exec postgres-db psql -U postgres -d app_db -c 'select id, full_name, jurisdiction_id, primary_zip_code, created_at from api.offeders order by id desc limit 10;'
```

## Error Handling

- `200`: stores offenders and advances the cursor.
- `422`: records the batch as `split`, then tries smaller parts.
- `422` with a single ZIP: records `skipped` and advances the cursor so the process does not get stuck.
- `403 Cloudflare`: waits and retries.
- Fatal error: records `failed` and stops the process without advancing the cursor for the failed batch.

## Useful Options

```bash
--all                  Process all pending ZIP codes.
--limit 100            Process only a specific number of ZIP codes.
--batch-size 5         Number of ZIP codes per request.
--delay-seconds 10     Wait time between real API requests.
--timeout-seconds 300  Timeout per request.
--dry-run              Test without saving data or advancing the cursor.
--start-after-id 1000  Start after a specific zipcode_id.
--progress-report-csv  Export ZIP batch progress to CSV and exit.
--progress-status      Filter the progress CSV by status. Can be repeated.
--offenders-export-csv Export the consolidated offender master CSV and exit.
```

## Dry Run

```bash
python -m app.etl.nsopw_zip_etl --limit 5 --batch-size 5 --delay-seconds 10 --timeout-seconds 300 --dry-run
```

## CourtListener Bulk Docket Discovery

Use CourtListener bulk dockets to discover many new case candidates without spending API
search requests. This scans the compressed docket CSV in streaming mode, keeps only
hotel/motel + trafficking/TVPRA candidates, imports them into Postgres, and seeds the
enrichment queue.

```bash
cd /Users/juanjose/Desktop/backend/DataFlow
source ~/.zshrc
export DATABASE_URL="postgresql://postgres:postgres@localhost:5433/app_db"

.venv/bin/python -m app.etl.courtlistener_cases \
  --discover-bulk-dockets "https://com-courtlistener-storage.s3-us-west-2.amazonaws.com/bulk-data/dockets-2026-06-30.csv.bz2" \
  --bulk-discovery-mode comprehensive \
  --code-sections-xlsx /Users/juanjose/Downloads/commercial_sex_trafficking_penal_code_reference.xlsx \
  --include-all-code-categories \
  --limit 1000 \
  --skip-candidates 0 \
  --output-json data/courtlistener/bulk_dockets_comprehensive_candidates_001.json \
  --save-to-db \
  --seed-enrichment-queue-after-import
```

For the next discovery batch, keep the same limit and increase `--skip-candidates`:

```bash
.venv/bin/python -m app.etl.courtlistener_cases \
  --discover-bulk-dockets "https://com-courtlistener-storage.s3-us-west-2.amazonaws.com/bulk-data/dockets-2026-06-30.csv.bz2" \
  --bulk-discovery-mode comprehensive \
  --code-sections-xlsx /Users/juanjose/Downloads/commercial_sex_trafficking_penal_code_reference.xlsx \
  --include-all-code-categories \
  --limit 1000 \
  --skip-candidates 1000 \
  --output-json data/courtlistener/bulk_dockets_comprehensive_candidates_002.json \
  --save-to-db
```

Monitor the enrichment queue:

```sql
select job_type, status, count(*)
from api.courtlistener_enrichment_jobs
group by job_type, status
order by job_type, status;
```
