# CourtListener Cloud Workers

This project can run in the cloud as either the FastAPI app or as CourtListener workers.

## Required Environment

```bash
DATABASE_URL="postgresql://USER:PASSWORD@HOST:5432/DB"
COURTLISTENER_TOKEN="your_courtlistener_token"
```

## CourtListener-Only Schema

For a clean cloud test, apply only the CourtListener tables:

```bash
psql "$DATABASE_URL" -f database/courtlistener_schema.sql
```

This creates the `api.hotel_trafficking_*`, `api.courtlistener_search_jobs`,
and `api.courtlistener_enrichment_jobs` objects. It does not create NSOPW
offender or ZIP-code tables.

## Build

```bash
docker build -t dataflow-courtlistener .
```

## API Process

Default container command:

```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## Seed Queue Job

Creates enrichment jobs for cases already in Postgres.

```bash
docker run --rm \
  -e DATABASE_URL="$DATABASE_URL" \
  -e COURTLISTENER_TOKEN="$COURTLISTENER_TOKEN" \
  -e COURTLISTENER_WORKER_MODE="seed_queue" \
  -e COURTLISTENER_ENRICH_LIMIT="100000" \
  dataflow-courtlistener \
  python -m app.etl.courtlistener_cloud_worker
```

## Enrichment Worker

Processes pending jobs for defendants, attorneys, documents, related districts, plaintiffs, and party type.

```bash
docker run --rm \
  -e DATABASE_URL="$DATABASE_URL" \
  -e COURTLISTENER_TOKEN="$COURTLISTENER_TOKEN" \
  -e COURTLISTENER_WORKER_MODE="enrich_once" \
  -e COURTLISTENER_ENRICH_LIMIT="50" \
  -e COURTLISTENER_WORKER_ID="cloud-enrich-01" \
  dataflow-courtlistener \
  python -m app.etl.courtlistener_cloud_worker
```

Recommended schedule: every 15 to 30 minutes. Use smaller limits when CourtListener returns long waits.

## Search Worker

Searches for new broad sex-trafficking cases and saves them to Postgres.
Search progress is stored in `api.courtlistener_search_jobs`, including the
CourtListener `next_url` cursor. Use `COURTLISTENER_SEARCH_LIMIT=0` to keep
following pages until CourtListener returns no next page or asks for a long wait.

```bash
docker run --rm \
  -e DATABASE_URL="$DATABASE_URL" \
  -e COURTLISTENER_TOKEN="$COURTLISTENER_TOKEN" \
  -e COURTLISTENER_WORKER_MODE="search_once" \
  -e COURTLISTENER_SEARCH_LIMIT="0" \
  -e COURTLISTENER_SEARCH_QUERIES=$'\"sex trafficking\"\\n\"human trafficking\"\\n\"TVPRA\"\\n\"18 U.S.C. § 1595\"\\n\"18 U.S.C. § 1591\"' \
  dataflow-courtlistener \
  python -m app.etl.courtlistener_cloud_worker
```

To inspect search progress in DBeaver:

```sql
select
    id,
    query,
    status,
    completed,
    next_url is not null as has_next_url,
    last_results_count,
    last_wait_seconds,
    run_after,
    updated_at
from api.courtlistener_search_jobs
order by id;
```

## Loop Worker

Runs seed, enrichment, and optional searches repeatedly.

```bash
docker run --rm \
  -e DATABASE_URL="$DATABASE_URL" \
  -e COURTLISTENER_TOKEN="$COURTLISTENER_TOKEN" \
  -e COURTLISTENER_WORKER_MODE="loop" \
  -e COURTLISTENER_LOOP_SLEEP_SECONDS="900" \
  -e COURTLISTENER_ENRICH_LIMIT="25" \
  dataflow-courtlistener \
  python -m app.etl.courtlistener_cloud_worker
```

## Rate Limits

CourtListener can return long waits. The ETL records deferred enrichment jobs in Postgres and search workers save cursor state so the next run can resume. Prefer several small scheduled runs over one aggressive worker.
