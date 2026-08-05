from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg
import requests
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


DEFAULT_DATABASE_URL = "postgresql://postgres:postgres@localhost:5432/app_db"
DEFAULT_API_URL = "https://nsopw-api.ojp.gov/nsopw/v1/v1.0/search"
DEFAULT_BATCH_SIZE = 20
PROGRESS_REPORT_FIELDS = [
    "first_zipcode_id",
    "last_zipcode_id",
    "first_zip",
    "last_zip",
    "zip_count",
    "status",
    "offenders_returned",
    "imported_count",
    "skipped_count",
    "error_message",
    "started_at",
    "finished_at",
    "updated_at",
]
OFFENDERS_EXPORT_FIELDS = [
    "id",
    "jurisdiction_id",
    "offender_uri",
    "image_uri",
    "full_name",
    "given_name",
    "middle_name",
    "sur_name",
    "aliases",
    "gender",
    "dob_raw",
    "date_of_birth",
    "age_at_fetch",
    "absconder",
    "primary_location_type",
    "primary_street_address",
    "primary_city",
    "primary_state",
    "primary_zip_code",
    "primary_latitude",
    "primary_longitude",
    "locations",
    "profile_fetch_status",
    "profile_fetched_at",
    "first_seen_at",
    "last_seen_at",
    "updated_at",
]


class ForbiddenEndpointError(RuntimeError):
    pass


class BatchRejectedError(RuntimeError):
    pass


@dataclass
class RequestThrottle:
    delay_seconds: float
    last_request_at: float | None = None

    def wait(self) -> None:
        if self.delay_seconds <= 0:
            return

        now = time.monotonic()
        if self.last_request_at is not None:
            elapsed = now - self.last_request_at
            wait_seconds = self.delay_seconds - elapsed
            if wait_seconds > 0:
                logging.info("Throttling %.1fs before next NSOPW request.", wait_seconds)
                time.sleep(wait_seconds)

        self.last_request_at = time.monotonic()


@dataclass(frozen=True)
class ZipcodeJob:
    id: int
    zip: str
    city: str


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Load NSOPW offenders by zipcode into api.offeders."
    )
    parser.add_argument("--database-url", default=os.getenv("DATABASE_URL", DEFAULT_DATABASE_URL))
    parser.add_argument("--api-url", default=os.getenv("NSOPW_API_URL", DEFAULT_API_URL))
    parser.add_argument("--limit", type=int, default=int(os.getenv("NSOPW_ETL_LIMIT", "20")))
    parser.add_argument("--all", action="store_true")
    parser.add_argument(
        "--batch-size",
        type=int,
        default=int(os.getenv("NSOPW_ETL_BATCH_SIZE", str(DEFAULT_BATCH_SIZE))),
        help="Number of zipcodes sent in each NSOPW request.",
    )
    parser.add_argument(
        "--delay-seconds",
        type=float,
        default=float(os.getenv("NSOPW_ETL_DELAY_SECONDS", "20.0")),
    )
    parser.add_argument(
        "--start-after-id",
        "--start-after",
        dest="start_after_id",
        type=int,
        default=(
            int(os.getenv("NSOPW_ETL_START_AFTER_ID"))
            if os.getenv("NSOPW_ETL_START_AFTER_ID")
            else None
        ),
        help="Override cursor and start after this api.zipcodes.id.",
    )
    parser.add_argument(
        "--timeout-seconds",
        type=float,
        default=float(os.getenv("NSOPW_ETL_TIMEOUT_SECONDS", "45")),
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=int(os.getenv("NSOPW_ETL_MAX_RETRIES", "3")),
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--header", action="append", default=[], metavar="NAME: VALUE")
    parser.add_argument(
        "--progress-report-csv",
        type=Path,
        help="Write api.nsopw_zip_etl_progress rows to this CSV path and exit.",
    )
    parser.add_argument(
        "--progress-status",
        action="append",
        choices=["running", "succeeded", "skipped", "split", "failed"],
        help="Filter --progress-report-csv by status. Can be repeated.",
    )
    parser.add_argument(
        "--offenders-export-csv",
        type=Path,
        help="Write a flat CSV export of api.offeders to this path and exit.",
    )
    return parser.parse_args()


def parse_headers(header_values: list[str]) -> dict[str, str]:
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Origin": "https://www.nsopw.gov",
        "Referer": "https://www.nsopw.gov/",
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
    }

    cookie = os.getenv("NSOPW_COOKIE")
    if cookie:
        headers["Cookie"] = cookie

    env_headers = os.getenv("NSOPW_HEADERS", "")
    combined = [part.strip() for part in env_headers.splitlines() if part.strip()]
    combined.extend(header_values)

    for header in combined:
        if ":" not in header:
            raise SystemExit(f"Invalid header format: {header!r}. Use 'Name: value'.")
        name, value = header.split(":", 1)
        headers[name.strip()] = value.strip()

    return headers


def ensure_process_table(conn: psycopg.Connection[dict[str, Any]]) -> None:
    with conn.cursor() as cur:
        cur.execute('create table if not exists api.process_number ("on" varchar null)')
        cur.execute(
            """
            insert into api.process_number ("on")
            select '0'
            where not exists (select 1 from api.process_number)
            """
        )
        cur.execute('update api.process_number set "on" = \'0\' where "on" is null')
    conn.commit()


def ensure_progress_table(conn: psycopg.Connection[dict[str, Any]]) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            create table if not exists api.nsopw_zip_etl_progress (
                id bigint generated by default as identity primary key,
                first_zipcode_id bigint not null,
                last_zipcode_id bigint not null,
                first_zip text not null,
                last_zip text not null,
                zip_count integer not null,
                zips text[] not null,
                status text not null
                    check (status in ('running', 'succeeded', 'skipped', 'split', 'failed')),
                offenders_returned integer not null default 0,
                imported_count integer not null default 0,
                skipped_count integer not null default 0,
                error_message text,
                dry_run boolean not null default false,
                started_at timestamptz not null default now(),
                finished_at timestamptz,
                updated_at timestamptz not null default now(),
                unique (first_zipcode_id, last_zipcode_id)
            )
            """
        )
        cur.execute(
            """
            create index if not exists idx_nsopw_zip_etl_progress_status
            on api.nsopw_zip_etl_progress (status)
            """
        )
        cur.execute(
            """
            create index if not exists idx_nsopw_zip_etl_progress_started_at
            on api.nsopw_zip_etl_progress (started_at)
            """
        )
    conn.commit()


def record_batch_progress(
    conn: psycopg.Connection[dict[str, Any]],
    *,
    batch: Sequence[ZipcodeJob],
    status: str,
    offenders_returned: int,
    imported_count: int,
    skipped_count: int,
    error_message: str | None,
    dry_run: bool,
) -> None:
    first_job = batch[0]
    last_job = batch[-1]
    zips = [job.zip for job in batch]

    with conn.cursor() as cur:
        cur.execute(
            """
            insert into api.nsopw_zip_etl_progress (
                first_zipcode_id,
                last_zipcode_id,
                first_zip,
                last_zip,
                zip_count,
                zips,
                status,
                offenders_returned,
                imported_count,
                skipped_count,
                error_message,
                dry_run,
                finished_at,
                updated_at
            )
            values (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                case when %s = 'running' then null else now() end,
                now()
            )
            on conflict (first_zipcode_id, last_zipcode_id)
            do update set
                first_zip = excluded.first_zip,
                last_zip = excluded.last_zip,
                zip_count = excluded.zip_count,
                zips = excluded.zips,
                status = excluded.status,
                offenders_returned = excluded.offenders_returned,
                imported_count = excluded.imported_count,
                skipped_count = excluded.skipped_count,
                error_message = excluded.error_message,
                dry_run = excluded.dry_run,
                finished_at = excluded.finished_at,
                updated_at = now()
            """,
            (
                first_job.id,
                last_job.id,
                first_job.zip,
                last_job.zip,
                len(batch),
                zips,
                status,
                offenders_returned,
                imported_count,
                skipped_count,
                error_message,
                dry_run,
                status,
            ),
        )


def fetch_progress_rows(
    conn: psycopg.Connection[dict[str, Any]],
    *,
    statuses: Sequence[str] | None,
) -> list[dict[str, Any]]:
    where_clause = ""
    params: tuple[Any, ...] | None = None
    if statuses:
        where_clause = "where status = any(%s)"
        params = (list(statuses),)

    with conn.cursor() as cur:
        cur.execute(
            f"""
            select
                first_zipcode_id,
                last_zipcode_id,
                first_zip,
                last_zip,
                zip_count,
                status,
                offenders_returned,
                imported_count,
                skipped_count,
                error_message,
                started_at,
                finished_at,
                updated_at
            from api.nsopw_zip_etl_progress
            {where_clause}
            order by updated_at desc, first_zipcode_id desc
            """,
            params,
        )
        return list(cur.fetchall())


def write_progress_report_csv(
    conn: psycopg.Connection[dict[str, Any]],
    *,
    output_path: Path,
    statuses: Sequence[str] | None,
) -> int:
    rows = fetch_progress_rows(conn, statuses=statuses)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with output_path.open("w", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=PROGRESS_REPORT_FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow({field: row.get(field) for field in PROGRESS_REPORT_FIELDS})

    return len(rows)


def serialize_csv_value(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return value


def fetch_offender_export_rows(conn: psycopg.Connection[dict[str, Any]]) -> list[dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(
            """
            select
                id,
                jurisdiction_id,
                offender_uri,
                image_uri,
                full_name,
                given_name,
                middle_name,
                sur_name,
                aliases,
                gender,
                dob_raw,
                date_of_birth,
                age_at_fetch,
                absconder,
                primary_location_type,
                primary_street_address,
                primary_city,
                primary_state,
                primary_zip_code,
                primary_latitude,
                primary_longitude,
                locations,
                profile_fetch_status,
                profile_fetched_at,
                first_seen_at,
                last_seen_at,
                updated_at
            from api.offeders
            order by id
            """
        )
        return list(cur.fetchall())


def write_offenders_export_csv(
    conn: psycopg.Connection[dict[str, Any]],
    *,
    output_path: Path,
) -> int:
    rows = fetch_offender_export_rows(conn)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with output_path.open("w", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=OFFENDERS_EXPORT_FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow(
                {
                    field: serialize_csv_value(row.get(field))
                    for field in OFFENDERS_EXPORT_FIELDS
                }
            )

    return len(rows)


def get_last_processed_id(conn: psycopg.Connection[dict[str, Any]]) -> int:
    with conn.cursor() as cur:
        cur.execute('select "on" from api.process_number limit 1')
        row = cur.fetchone()
    if not row or row["on"] in (None, ""):
        return 0
    return int(row["on"])


def update_last_processed_id(
    conn: psycopg.Connection[dict[str, Any]],
    zipcode_id: int,
) -> None:
    with conn.cursor() as cur:
        cur.execute('update api.process_number set "on" = %s', (str(zipcode_id),))
        if cur.rowcount == 0:
            cur.execute('insert into api.process_number ("on") values (%s)', (str(zipcode_id),))


def fetch_zipcode_jobs(
    conn: psycopg.Connection[dict[str, Any]],
    *,
    last_processed_id: int,
    limit: int,
) -> list[ZipcodeJob]:
    with conn.cursor() as cur:
        cur.execute(
            """
            select id, zip, city
            from api.zipcodes
            where id > %s
            order by id
            limit %s
            """,
            (last_processed_id, limit),
        )
        rows = cur.fetchall()

    return [ZipcodeJob(id=row["id"], zip=row["zip"], city=row["city"]) for row in rows]


def chunk_jobs(jobs: Sequence[ZipcodeJob], batch_size: int) -> list[list[ZipcodeJob]]:
    return [list(jobs[index : index + batch_size]) for index in range(0, len(jobs), batch_size)]


def build_request_body(jobs: Sequence[ZipcodeJob]) -> dict[str, Any]:
    return {
        "firstName": "",
        "lastName": "",
        "city": "",
        "county": "",
        "zips": [job.zip for job in jobs],
        "clientIp": "",
    }


def is_cloudflare_challenge(response: requests.Response) -> bool:
    text = response.text.lower()
    return (
        "just a moment" in text
        or "challenges.cloudflare.com" in text
        or "enable javascript and cookies" in text
        or "cloudflare" in response.headers.get("server", "").lower()
    )


def request_nsopw(
    session: requests.Session,
    *,
    api_url: str,
    jobs: Sequence[ZipcodeJob],
    max_retries: int,
    timeout_seconds: float,
    throttle: RequestThrottle,
) -> dict[str, Any]:
    body = build_request_body(jobs)
    first_job = jobs[0]
    last_job = jobs[-1]

    for attempt in range(max_retries + 1):
        try:
            throttle.wait()
            response = session.post(api_url, json=body, timeout=timeout_seconds)

            logging.info(
                "NSOPW response zipcode_id=%s-%s zip=%s-%s count=%s status=%s",
                first_job.id,
                last_job.id,
                first_job.zip,
                last_job.zip,
                len(jobs),
                response.status_code,
            )

            if response.status_code == 403:
                if is_cloudflare_challenge(response):
                    if attempt >= max_retries:
                        raise ForbiddenEndpointError(
                            "Cloudflare bloqueó el request despues de varios reintentos. "
                            "Pausa el proceso unos minutos o revisa cookies si vuelve a pasar."
                        )

                    sleep_seconds = max(60, int(throttle.delay_seconds * (attempt + 1)))
                    logging.warning(
                        (
                            "Cloudflare blocked zipcode_id=%s-%s zip=%s-%s. "
                            "Retrying in %ss."
                        ),
                        first_job.id,
                        last_job.id,
                        first_job.zip,
                        last_job.zip,
                        sleep_seconds,
                    )
                    time.sleep(sleep_seconds)
                    continue

                raise ForbiddenEndpointError("NSOPW returned 403 Forbidden.")

            if response.status_code == 422:
                raise BatchRejectedError(
                    "NSOPW rejected this ZIP batch with 422. Response body: "
                    f"{response.text[:1000]}"
                )

            response.raise_for_status()

            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("NSOPW response must be a JSON object")

            return payload

        except ForbiddenEndpointError:
            raise

        except BatchRejectedError:
            raise

        except (requests.RequestException, ValueError) as exc:
            if attempt >= max_retries:
                raise

            sleep_seconds = min(2**attempt, 30)
            logging.warning(
                "Temporary failure for zipcode_id=%s-%s zip=%s-%s: %s. Retry in %ss.",
                first_job.id,
                last_job.id,
                first_job.zip,
                last_job.zip,
                exc,
                sleep_seconds,
            )
            time.sleep(sleep_seconds)

    raise RuntimeError("unreachable retry state")


def import_offenders(
    conn: psycopg.Connection[dict[str, Any]],
    payload: dict[str, Any],
) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "select count(*) as imported_count from api.import_offeders(%s::jsonb)",
            (Jsonb(payload),),
        )
        row = cur.fetchone()

    return int(row["imported_count"] if row else 0)


def process_batch(
    *,
    conn: psycopg.Connection[dict[str, Any]],
    session: requests.Session,
    api_url: str,
    batch: Sequence[ZipcodeJob],
    max_retries: int,
    timeout_seconds: float,
    throttle: RequestThrottle,
    dry_run: bool,
) -> tuple[int, int, int]:
    first_job = batch[0]
    last_job = batch[-1]

    try:
        if not dry_run:
            record_batch_progress(
                conn,
                batch=batch,
                status="running",
                offenders_returned=0,
                imported_count=0,
                skipped_count=0,
                error_message=None,
                dry_run=dry_run,
            )
            conn.commit()

        payload = request_nsopw(
            session,
            api_url=api_url,
            jobs=batch,
            max_retries=max_retries,
            timeout_seconds=timeout_seconds,
            throttle=throttle,
        )
    except BatchRejectedError as exc:
        if len(batch) == 1:
            logging.warning(
                (
                    "Skipping rejected single ZIP zipcode_id=%s zip=%s. "
                    "Cursor will advance to avoid blocking. Reason: %s"
                ),
                first_job.id,
                first_job.zip,
                exc,
            )
            if not dry_run:
                record_batch_progress(
                    conn,
                    batch=batch,
                    status="skipped",
                    offenders_returned=0,
                    imported_count=0,
                    skipped_count=1,
                    error_message=str(exc),
                    dry_run=dry_run,
                )
                update_last_processed_id(conn, first_job.id)
                conn.commit()
            return 0, 0, 1

        split_at = len(batch) // 2
        left = batch[:split_at]
        right = batch[split_at:]

        logging.warning(
            (
                "Batch rejected zipcode_id=%s-%s zip=%s-%s count=%s. "
                "Splitting into %s and %s ZIPs."
            ),
            first_job.id,
            last_job.id,
            first_job.zip,
            last_job.zip,
            len(batch),
            len(left),
            len(right),
        )
        if not dry_run:
            record_batch_progress(
                conn,
                batch=batch,
                status="split",
                offenders_returned=0,
                imported_count=0,
                skipped_count=0,
                error_message=str(exc),
                dry_run=dry_run,
            )
            conn.commit()

        left_offenders, left_imported, left_skipped = process_batch(
            conn=conn,
            session=session,
            api_url=api_url,
            batch=left,
            max_retries=max_retries,
            timeout_seconds=timeout_seconds,
            throttle=throttle,
            dry_run=dry_run,
        )
        right_offenders, right_imported, right_skipped = process_batch(
            conn=conn,
            session=session,
            api_url=api_url,
            batch=right,
            max_retries=max_retries,
            timeout_seconds=timeout_seconds,
            throttle=throttle,
            dry_run=dry_run,
        )
        return (
            left_offenders + right_offenders,
            left_imported + right_imported,
            left_skipped + right_skipped,
        )
    except (ForbiddenEndpointError, requests.RequestException, ValueError) as exc:
        if not dry_run:
            record_batch_progress(
                conn,
                batch=batch,
                status="failed",
                offenders_returned=0,
                imported_count=0,
                skipped_count=0,
                error_message=str(exc),
                dry_run=dry_run,
            )
            conn.commit()
        raise

    offenders = payload.get("offenders") or []

    if not isinstance(offenders, list):
        exc = ValueError("NSOPW response field 'offenders' must be an array")
        if not dry_run:
            record_batch_progress(
                conn,
                batch=batch,
                status="failed",
                offenders_returned=0,
                imported_count=0,
                skipped_count=0,
                error_message=str(exc),
                dry_run=dry_run,
            )
            conn.commit()
        raise exc

    offender_count = len(offenders)

    if dry_run:
        logging.info(
            (
                "[dry-run] saved_candidate zipcode_id=%s-%s zip=%s-%s "
                "zip_count=%s offenders=%s cursor_would_be=%s"
            ),
            first_job.id,
            last_job.id,
            first_job.zip,
            last_job.zip,
            len(batch),
            offender_count,
            last_job.id,
        )
        return offender_count, 0, 0

    imported_count = import_offenders(conn, payload)
    record_batch_progress(
        conn,
        batch=batch,
        status="succeeded",
        offenders_returned=offender_count,
        imported_count=imported_count,
        skipped_count=0,
        error_message=None,
        dry_run=dry_run,
    )
    update_last_processed_id(conn, last_job.id)
    conn.commit()

    logging.info(
        (
            "Saved zipcode_id=%s-%s zip=%s-%s zip_count=%s "
            "offenders_returned=%s imported=%s cursor_id=%s"
        ),
        first_job.id,
        last_job.id,
        first_job.zip,
        last_job.zip,
        len(batch),
        offender_count,
        imported_count,
        last_job.id,
    )

    return offender_count, imported_count, 0


def run() -> None:
    args = parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    if not args.all and args.limit < 1:
        raise SystemExit("--limit must be greater than zero")
    if args.batch_size < 1:
        raise SystemExit("--batch-size must be greater than zero")

    with psycopg.connect(args.database_url, row_factory=dict_row) as conn:
        ensure_process_table(conn)
        ensure_progress_table(conn)

        if args.progress_report_csv:
            written_count = write_progress_report_csv(
                conn,
                output_path=args.progress_report_csv,
                statuses=args.progress_status,
            )
            logging.info(
                "Wrote %s NSOPW progress rows to %s.",
                written_count,
                args.progress_report_csv,
            )
            return

        if args.offenders_export_csv:
            written_count = write_offenders_export_csv(
                conn,
                output_path=args.offenders_export_csv,
            )
            logging.info(
                "Wrote %s NSOPW offender rows to %s.",
                written_count,
                args.offenders_export_csv,
            )
            return

        cursor_id = (
            args.start_after_id
            if args.start_after_id is not None
            else get_last_processed_id(conn)
        )

        limit = 2_147_483_647 if args.all else args.limit

        jobs = fetch_zipcode_jobs(
            conn,
            last_processed_id=cursor_id,
            limit=limit,
        )
        batches = chunk_jobs(jobs, args.batch_size)

        logging.info(
            (
                "Starting ETL after zipcode_id=%s. Zipcodes loaded=%s. "
                "Batch size=%s. Requests=%s. Delay=%ss."
            ),
            cursor_id,
            len(jobs),
            args.batch_size,
            len(batches),
            args.delay_seconds,
        )

        if not batches:
            logging.info("No pending zipcodes found.")
            return

        headers = parse_headers(args.header)

        safe_headers = dict(headers)
        if "Cookie" in safe_headers:
            safe_headers["Cookie"] = "***hidden***"

        logging.info("Using headers: %s", safe_headers)

        try:
            with requests.Session() as session:
                session.headers.update(headers)
                throttle = RequestThrottle(delay_seconds=args.delay_seconds)

                for index, batch in enumerate(batches, start=1):
                    first_job = batch[0]
                    last_job = batch[-1]
                    zip_list = [job.zip for job in batch]

                    logging.info(
                        (
                            "Processing request %s/%s zipcode_id=%s-%s "
                            "zip=%s-%s zip_count=%s zips=%s"
                        ),
                        index,
                        len(batches),
                        first_job.id,
                        last_job.id,
                        first_job.zip,
                        last_job.zip,
                        len(batch),
                        zip_list,
                    )

                    offender_count, imported_count, skipped_count = process_batch(
                        conn=conn,
                        session=session,
                        api_url=args.api_url,
                        batch=batch,
                        max_retries=args.max_retries,
                        timeout_seconds=args.timeout_seconds,
                        throttle=throttle,
                        dry_run=args.dry_run,
                    )

                    logging.info(
                        (
                            "Finished request %s/%s zipcode_id=%s-%s "
                            "offenders_returned=%s imported=%s skipped_zips=%s"
                        ),
                        index,
                        len(batches),
                        first_job.id,
                        last_job.id,
                        offender_count,
                        imported_count,
                        skipped_count,
                    )

        except ForbiddenEndpointError as exc:
            raise SystemExit(str(exc)) from exc


if __name__ == "__main__":
    run()
