from __future__ import annotations

import csv
from typing import Any

from app.etl.nsopw_zip_etl import (
    RequestThrottle,
    ZipcodeJob,
    ensure_progress_table,
    process_batch,
    record_batch_progress,
    write_offenders_export_csv,
    write_progress_report_csv,
)


class FakeCursor:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.statements: list[tuple[str, tuple[Any, ...] | None]] = []
        self.rows = rows or []

    def __enter__(self) -> FakeCursor:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> None:
        self.statements.append((sql, params))

    def fetchall(self) -> list[dict[str, Any]]:
        return self.rows


class FakeConnection:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.cursor_instance = FakeCursor(rows)
        self.commits = 0

    def cursor(self) -> FakeCursor:
        return self.cursor_instance

    def commit(self) -> None:
        self.commits += 1


def test_ensure_progress_table_creates_audit_table_and_indexes() -> None:
    conn = FakeConnection()

    ensure_progress_table(conn)

    sql = "\n".join(statement for statement, _params in conn.cursor_instance.statements)
    assert "create table if not exists api.nsopw_zip_etl_progress" in sql
    assert "create index if not exists idx_nsopw_zip_etl_progress_status" in sql
    assert "create index if not exists idx_nsopw_zip_etl_progress_started_at" in sql
    assert conn.commits == 1


def test_record_batch_progress_upserts_batch_status() -> None:
    conn = FakeConnection()
    batch = [
        ZipcodeJob(id=101, zip="72764", city="SPRINGDALE"),
        ZipcodeJob(id=102, zip="72765", city="SPRINGTOWN"),
    ]

    record_batch_progress(
        conn,
        batch=batch,
        status="succeeded",
        offenders_returned=3,
        imported_count=2,
        skipped_count=0,
        error_message=None,
        dry_run=False,
    )

    statement, params = conn.cursor_instance.statements[-1]
    assert "insert into api.nsopw_zip_etl_progress" in statement
    assert "on conflict (first_zipcode_id, last_zipcode_id)" in statement
    assert params[:-1] == (
        101,
        102,
        "72764",
        "72765",
        2,
        ["72764", "72765"],
        "succeeded",
        3,
        2,
        0,
        None,
        False,
    )
    assert params[-1] == "succeeded"


def test_process_batch_records_failed_when_payload_shape_is_invalid(monkeypatch) -> None:
    conn = FakeConnection()
    batch = [ZipcodeJob(id=201, zip="10001", city="NEW YORK")]

    def fake_request_nsopw(*args: object, **kwargs: object) -> dict[str, object]:
        return {"offenders": "not-a-list"}

    monkeypatch.setattr("app.etl.nsopw_zip_etl.request_nsopw", fake_request_nsopw)

    try:
        process_batch(
            conn=conn,
            session=object(),
            api_url="https://example.test",
            batch=batch,
            max_retries=0,
            timeout_seconds=1,
            throttle=RequestThrottle(delay_seconds=0),
            dry_run=False,
        )
    except ValueError as exc:
        assert "offenders" in str(exc)
    else:
        raise AssertionError("Expected invalid payload shape to fail")

    progress_params = [
        params
        for statement, params in conn.cursor_instance.statements
        if "insert into api.nsopw_zip_etl_progress" in statement
    ]
    assert progress_params[-1][6] == "failed"
    assert "offenders" in progress_params[-1][10]


def test_write_progress_report_csv_exports_operational_rows(tmp_path) -> None:
    conn = FakeConnection(
        rows=[
            {
                "first_zipcode_id": 101,
                "last_zipcode_id": 102,
                "first_zip": "72764",
                "last_zip": "72765",
                "zip_count": 2,
                "status": "succeeded",
                "offenders_returned": 3,
                "imported_count": 2,
                "skipped_count": 0,
                "error_message": None,
                "started_at": "2026-07-28 22:00:00+00",
                "finished_at": "2026-07-28 22:01:00+00",
                "updated_at": "2026-07-28 22:01:00+00",
            }
        ]
    )
    output_path = tmp_path / "nsopw-progress.csv"

    written_count = write_progress_report_csv(
        conn,
        output_path=output_path,
        statuses=["succeeded"],
    )

    assert written_count == 1
    statement, params = conn.cursor_instance.statements[-1]
    assert "from api.nsopw_zip_etl_progress" in statement
    assert "where status = any(%s)" in statement
    assert params == (["succeeded"],)

    with output_path.open(newline="") as file:
        rows = list(csv.DictReader(file))

    assert rows == [
        {
            "first_zipcode_id": "101",
            "last_zipcode_id": "102",
            "first_zip": "72764",
            "last_zip": "72765",
            "zip_count": "2",
            "status": "succeeded",
            "offenders_returned": "3",
            "imported_count": "2",
            "skipped_count": "0",
            "error_message": "",
            "started_at": "2026-07-28 22:00:00+00",
            "finished_at": "2026-07-28 22:01:00+00",
            "updated_at": "2026-07-28 22:01:00+00",
        }
    ]


def test_write_offenders_export_csv_exports_master_dataset(tmp_path) -> None:
    conn = FakeConnection(
        rows=[
            {
                "id": 77,
                "jurisdiction_id": "AR",
                "offender_uri": "https://registry.test/offender/77",
                "image_uri": "https://registry.test/offender/77.jpg",
                "full_name": "Jane Doe",
                "given_name": "Jane",
                "middle_name": None,
                "sur_name": "Doe",
                "aliases": ["J Doe"],
                "gender": "F",
                "dob_raw": "1980-01-02",
                "date_of_birth": "1980-01-02",
                "age_at_fetch": 46,
                "absconder": False,
                "primary_location_type": "RESIDENCE",
                "primary_street_address": "10 Main St",
                "primary_city": "Springdale",
                "primary_state": "AR",
                "primary_zip_code": "72764",
                "primary_latitude": "36.18",
                "primary_longitude": "-94.13",
                "locations": [{"city": "Springdale"}],
                "profile_fetch_status": "fetched",
                "profile_fetched_at": "2026-07-28 22:10:00+00",
                "first_seen_at": "2026-07-28 22:00:00+00",
                "last_seen_at": "2026-07-28 22:10:00+00",
                "updated_at": "2026-07-28 22:10:00+00",
            }
        ]
    )
    output_path = tmp_path / "offenders-master.csv"

    written_count = write_offenders_export_csv(conn, output_path=output_path)

    assert written_count == 1
    statement, params = conn.cursor_instance.statements[-1]
    assert "from api.offeders" in statement
    assert "order by id" in statement
    assert params is None

    with output_path.open(newline="") as file:
        rows = list(csv.DictReader(file))

    assert rows[0]["id"] == "77"
    assert rows[0]["full_name"] == "Jane Doe"
    assert rows[0]["aliases"] == '["J Doe"]'
    assert rows[0]["locations"] == '[{"city":"Springdale"}]'
    assert rows[0]["profile_fetch_status"] == "fetched"
