from __future__ import annotations

import argparse
import logging
import os
import time
from dataclasses import dataclass
from collections.abc import Sequence
from typing import Any

import psycopg
import requests
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


DEFAULT_DATABASE_URL = "postgresql://postgres:postgres@localhost:5432/app_db"
DEFAULT_API_URL = "https://nsopw-api.ojp.gov/nsopw/v1/v1.0/search"
DEFAULT_BATCH_SIZE = 20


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

    offenders = payload.get("offenders") or []

    if not isinstance(offenders, list):
        raise ValueError("NSOPW response field 'offenders' must be an array")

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
