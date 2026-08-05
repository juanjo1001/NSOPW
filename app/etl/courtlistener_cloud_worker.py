"""Cloud-friendly worker wrapper for CourtListener ETL jobs."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from time import sleep

from app.etl import courtlistener_cases


DEFAULT_SEARCH_LIMIT = 0
DEFAULT_ENRICH_LIMIT = 50


def parse_search_queries(raw_queries: str | None) -> list[str]:
    if not raw_queries:
        return []
    return [line.strip() for line in raw_queries.splitlines() if line.strip()]


def build_enrichment_args(
    *,
    limit: int = DEFAULT_ENRICH_LIMIT,
    worker_id: str = "cloud-enrichment-worker",
) -> list[str]:
    return [
        "--run-enrichment-queue",
        "--enrich-limit",
        str(limit),
        "--delay-seconds",
        "5",
        "--max-retries",
        "2",
        "--retry-backoff-seconds",
        "60",
        "--max-rate-limit-wait-seconds",
        "180",
        "--queue-worker-id",
        worker_id,
    ]


def build_search_seed_args(queries: list[str]) -> list[str]:
    args = ["--seed-search-queue"]
    for query in queries:
        args.extend(["--search-job-query", query])
    return args


def build_search_queue_args(
    *,
    job_limit: int = 1,
    result_limit: int = DEFAULT_SEARCH_LIMIT,
    worker_id: str = "cloud-search-worker",
) -> list[str]:
    return [
        "--run-search-queue",
        "--search-job-limit",
        str(job_limit),
        "--limit",
        str(result_limit),
        "--max-retries",
        "8",
        "--retry-backoff-seconds",
        "180",
        "--max-rate-limit-wait-seconds",
        "600",
        "--queue-worker-id",
        worker_id,
    ]


def build_seed_queue_args(*, review_status: str, limit: int) -> list[str]:
    return [
        "--seed-enrichment-queue",
        "--enrich-review-status",
        review_status,
        "--enrich-limit",
        str(limit),
    ]


def run_courtlistener_args(args: list[str]) -> None:
    old_argv = sys.argv
    try:
        sys.argv = ["courtlistener_cases", *args]
        courtlistener_cases.main()
    finally:
        sys.argv = old_argv


def run_search_once(
    *,
    queries: list[str],
    limit: int,
    worker_id: str = "cloud-search-worker",
    runner: Callable[[list[str]], None] = run_courtlistener_args,
) -> None:
    if not queries:
        raise SystemExit("COURTLISTENER_SEARCH_QUERIES must contain at least one query.")
    runner(build_search_seed_args(queries))
    runner(build_search_queue_args(job_limit=len(queries), result_limit=limit, worker_id=worker_id))


def run_enrich_once(
    *,
    limit: int,
    worker_id: str,
    runner: Callable[[list[str]], None] = run_courtlistener_args,
) -> None:
    runner(build_enrichment_args(limit=limit, worker_id=worker_id))


def run_seed_queue(
    *,
    statuses: list[str],
    limit: int,
    runner: Callable[[list[str]], None] = run_courtlistener_args,
) -> None:
    for status in statuses:
        runner(build_seed_queue_args(review_status=status, limit=limit))


def main() -> None:
    mode = os.getenv("COURTLISTENER_WORKER_MODE", "enrich_once")
    search_limit = int(os.getenv("COURTLISTENER_SEARCH_LIMIT", str(DEFAULT_SEARCH_LIMIT)))
    enrich_limit = int(os.getenv("COURTLISTENER_ENRICH_LIMIT", str(DEFAULT_ENRICH_LIMIT)))
    loop_sleep_seconds = int(os.getenv("COURTLISTENER_LOOP_SLEEP_SECONDS", "300"))
    worker_id = os.getenv("COURTLISTENER_WORKER_ID", "cloud-enrichment-worker")
    queries = parse_search_queries(os.getenv("COURTLISTENER_SEARCH_QUERIES"))
    statuses = parse_search_queries(
        os.getenv("COURTLISTENER_SEED_REVIEW_STATUSES", "likely_relevant\nneeds_review")
    )

    while True:
        if mode == "search_once":
            run_search_once(
                queries=queries,
                limit=search_limit,
                worker_id=worker_id,
            )
        elif mode == "enrich_once":
            run_enrich_once(limit=enrich_limit, worker_id=worker_id)
        elif mode == "seed_queue":
            run_seed_queue(statuses=statuses, limit=enrich_limit)
        elif mode == "loop":
            run_seed_queue(statuses=statuses, limit=enrich_limit)
            run_enrich_once(limit=enrich_limit, worker_id=worker_id)
            if queries:
                run_search_once(
                    queries=queries,
                    limit=search_limit,
                    worker_id=worker_id,
                )
            sleep(loop_sleep_seconds)
            continue
        else:
            raise SystemExit(f"Unknown COURTLISTENER_WORKER_MODE: {mode}")
        return


if __name__ == "__main__":
    main()
