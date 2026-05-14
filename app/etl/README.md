# NSOPW ETL

This ETL reads ZIP codes from `api.zipcodes`, queries the NSOPW endpoint in batches, and stores the returned offenders in `api.offeders`.

## Script

```text
app/etl/nsopw_zip_etl.py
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

## What It Does

1. Reads the current cursor from `api.process_number."on"`.
2. Finds pending ZIP codes in `api.zipcodes` using `id > cursor`.
3. Groups ZIP codes into batches, usually 5 at a time.
4. Sends each batch to the NSOPW endpoint.
5. Stores all returned offenders in `api.offeders`.
6. Updates `api.process_number."on"` with the last processed `zipcode_id`.
7. Waits `--delay-seconds` before the next real API request.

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
- `422`: splits the batch into smaller parts.
- `422` with a single ZIP: skips that ZIP and advances the cursor so the process does not get stuck.
- `403 Cloudflare`: waits and retries.
- Fatal error: stops the process without advancing the cursor for the failed batch.

## Useful Options

```bash
--all                  Process all pending ZIP codes.
--limit 100            Process only a specific number of ZIP codes.
--batch-size 5         Number of ZIP codes per request.
--delay-seconds 10     Wait time between real API requests.
--timeout-seconds 300  Timeout per request.
--dry-run              Test without saving data or advancing the cursor.
--start-after-id 1000  Start after a specific zipcode_id.
```

## Dry Run

```bash
python -m app.etl.nsopw_zip_etl --limit 5 --batch-size 5 --delay-seconds 10 --timeout-seconds 300 --dry-run
```
