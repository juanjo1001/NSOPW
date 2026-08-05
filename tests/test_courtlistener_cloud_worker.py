from app.etl.courtlistener_cloud_worker import (
    build_enrichment_args,
    build_search_queue_args,
    parse_search_queries,
)


def test_parse_search_queries_splits_lines_and_ignores_blanks() -> None:
    queries = parse_search_queries('"sex trafficking"\n\n"TVPRA"\n  "18 U.S.C. § 1595"  ')

    assert queries == ['"sex trafficking"', '"TVPRA"', '"18 U.S.C. § 1595"']


def test_build_enrichment_args_includes_worker_id_and_limit() -> None:
    args = build_enrichment_args(limit=50, worker_id="cloud-worker-a")

    assert args == [
        "--run-enrichment-queue",
        "--enrich-limit",
        "50",
        "--delay-seconds",
        "5",
        "--max-retries",
        "2",
        "--retry-backoff-seconds",
        "60",
        "--max-rate-limit-wait-seconds",
        "180",
        "--queue-worker-id",
        "cloud-worker-a",
    ]


def test_build_search_queue_args_uses_zero_limit_for_all_results() -> None:
    args = build_search_queue_args(job_limit=2, result_limit=0, worker_id="search-a")

    assert args == [
        "--run-search-queue",
        "--search-job-limit",
        "2",
        "--limit",
        "0",
        "--max-retries",
        "8",
        "--retry-backoff-seconds",
        "180",
        "--max-rate-limit-wait-seconds",
        "600",
        "--queue-worker-id",
        "search-a",
    ]
