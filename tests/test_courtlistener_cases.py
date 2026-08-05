import json
from pathlib import Path

import pytest

from app.etl.courtlistener_cases import (
    build_code_section_queries,
    bulk_docket_summary_from_row,
    bulk_docket_is_relevant,
    bulk_code_section_matches,
    has_trafficking_signal,
    load_search_state,
    prepare_bulk_code_section_references,
    classify_party_case_type,
    classify_review_status,
    CourtListenerRateLimitDeferred,
    dedupe_case_summaries,
    enrich_summary_with_defendants,
    extract_possible_defendants,
    extract_defendants_from_parties,
    extract_defendant_attorney_links,
    extract_case_document_records_from_entry,
    extract_plaintiffs_by_district,
    extract_plaintiffs_text,
    extract_related_districts_text,
    fetch_attorney_for_id,
    fetch_defendants_for_docket,
    fetch_related_districts_text_for_docket,
    format_related_districts_text,
    hotel_case_db_record,
    hotel_case_defendant_records,
    hotel_case_match_records,
    load_code_section_references,
    should_replace_existing_defendants,
    normalize_defendant_name,
    defendant_normalization_record,
    case_summary_with_real_defendants,
    case_looks_like_related_district_candidate,
    normalize_api_token,
    parse_code_section_row,
    select_query_batch,
    needed_enrichment_job_types,
    discover_bulk_docket_candidates,
    search_code_section_queries,
    search_courtlistener,
    write_search_state,
    summarize_search_result,
    update_existing_party_case_type_for_case,
    write_json_output,
)


def test_extract_possible_defendants_from_case_name_and_hotel_parties() -> None:
    result = extract_possible_defendants(
        case_name="Jane Doe v. Wyndham Hotels and Resorts, Inc.",
        parties=[
            "Jane Doe",
            "Wyndham Hotels and Resorts, Inc.",
            "ABC Hospitality LLC",
        ],
    )

    assert result == [
        "Wyndham Hotels and Resorts, Inc.",
    ]


def test_extract_possible_defendants_keeps_hotel_related_parties() -> None:
    result = extract_possible_defendants(
        case_name="A.B. v. Unknown Business Entity",
        parties=[
            "A.B.",
            "Unknown Business Entity",
            "Red Roof Inns, Inc.",
            "Downtown Motel Operators LLC",
        ],
    )

    assert result == [
        "Unknown Business Entity",
        "Red Roof Inns, Inc.",
        "Downtown Motel Operators LLC",
    ]


def test_classify_party_case_type_person_vs_entity() -> None:
    assert classify_party_case_type(
        "A.H. v. Tacoma Hotel Motel LLC",
        ["Tacoma Hotel Motel LLC"],
    ) == "person_vs_entity"


def test_classify_party_case_type_person_vs_person() -> None:
    assert classify_party_case_type(
        "Jane Doe v. Kantilal Patel",
        ["Kantilal Patel"],
    ) == "person_vs_person"


def test_classify_party_case_type_entity_vs_entity() -> None:
    assert classify_party_case_type(
        "Liberty Mutual Fire Insurance Company v. Red Roof Inns, Inc.",
        ["Red Roof Inns, Inc."],
    ) == "entity_vs_entity"


def test_classify_party_case_type_in_re_as_entity_case() -> None:
    assert classify_party_case_type(
        "IN RE: Hotel Industry Sex Trafficking Litigation",
        [],
    ) == "entity_vs_entity"


def test_classify_party_case_type_entity_vs_person() -> None:
    assert classify_party_case_type(
        "United States v. Bongiovanni",
        ["Peter Gerace, Jr."],
    ) == "entity_vs_person"


def test_classify_party_case_type_government_defendant_as_person_vs_entity() -> None:
    assert classify_party_case_type(
        "Doe v. Baker County",
        ["Baker County"],
    ) == "person_vs_entity"


def test_classify_party_case_type_does_not_treat_banks_name_as_bank_entity() -> None:
    assert classify_party_case_type(
        "Jane Doe v. Banks",
        ["Banks"],
    ) == "person_vs_person"


def test_classify_party_case_type_foundation_plaintiff_as_entity_case() -> None:
    assert classify_party_case_type(
        "Woodhull Freedom Foundation v. USA",
        ["USA"],
    ) == "entity_vs_entity"


def test_classify_party_case_type_legal_services_plaintiff_as_entity_case() -> None:
    assert classify_party_case_type(
        "Community Legal Services in East Palo Alto v. United States Department of Health and Human Services",
        ["United States Department of Health and Human Services"],
    ) == "entity_vs_entity"


def test_case_looks_like_related_district_candidate_for_mdl_hotel_case() -> None:
    assert case_looks_like_related_district_candidate(
        {
            "case_name": "IN RE: Hotel Industry Sex Trafficking Litigation",
            "case_number": "MDL No. 3104",
            "district_code": "jpml",
            "source_payload": {},
        }
    ) is True


def test_case_looks_like_related_district_candidate_ignores_regular_case() -> None:
    assert case_looks_like_related_district_candidate(
        {
            "case_name": "A.H. v. Tacoma Hotel Motel LLC",
            "case_number": "3:24-cv-05710",
            "district_code": "wawd",
            "source_payload": {},
        }
    ) is False


def test_summarize_search_result_maps_case_fields_and_defendants() -> None:
    summary = summarize_search_result(
        {
            "caseName": "Doe v. Choice Hotels International, Inc.",
            "court": "District Court, S.D. Ohio",
            "court_id": "ohsd",
            "dateFiled": "2024-02-13",
            "dateTerminated": "2025-01-10",
            "docketNumber": "2:24-cv-00123",
            "cause": "Civil Remedies: Sex trafficking of children or TVPRA",
            "docket_id": 123,
            "party": [
                "Jane Doe",
                "Choice Hotels International, Inc.",
                "Local Hotel Owner LLC",
            ],
            "docket_absolute_url": "/docket/123/doe-v-choice-hotels/",
        }
    )

    assert summary == {
        "caseName": "Doe v. Choice Hotels International, Inc.",
        "dateFiled": "2024-02-13",
        "district": "District Court, S.D. Ohio",
        "districtCode": "ohsd",
        "caseNumber": "2:24-cv-00123",
        "docketId": 123,
        "cause": "Civil Remedies: Sex trafficking of children or TVPRA",
        "dateFinished": "2025-01-10",
        "possibleDefendants": ["Choice Hotels International, Inc.", "Local Hotel Owner LLC"],
        "parties": [
            "Jane Doe",
            "Choice Hotels International, Inc.",
            "Local Hotel Owner LLC",
        ],
        "url": "https://www.courtlistener.com/docket/123/doe-v-choice-hotels/",
    }


def test_extract_defendants_from_parties_uses_party_type_role() -> None:
    defendants = extract_defendants_from_parties(
        [
            {
                "name": "Jane Doe",
                "party_types": [{"docket_id": 123, "name": "Plaintiff"}],
            },
            {
                "name": "Wyndham Hotels and Resorts, Inc.",
                "party_types": [{"docket_id": 123, "name": "Defendant"}],
            },
            {
                "name": "Local Hotel Owner LLC",
                "party_types": [{"docket_id": 123, "name": "Defendant"}],
            },
        ],
        docket_id=123,
    )

    assert defendants == [
        "Wyndham Hotels and Resorts, Inc.",
        "Local Hotel Owner LLC",
    ]


def test_extract_defendants_from_parties_ignores_other_dockets() -> None:
    defendants = extract_defendants_from_parties(
        [
            {
                "name": "Wrong Case Hotel LLC",
                "party_types": [{"docket_id": 999, "name": "Defendant"}],
            },
            {
                "name": "Correct Case Motel LLC",
                "party_types": [{"docket_id": 123, "name": "Defendant"}],
            },
        ],
        docket_id=123,
    )

    assert defendants == ["Correct Case Motel LLC"]


def test_extract_defendant_attorney_links_groups_roles_for_defendant_attorneys() -> None:
    result = extract_defendant_attorney_links(
        [
            {
                "id": 10,
                "name": "Tacoma Hotel Motel LLC",
                "party_types": [{"docket_id": 123, "name": "Defendant"}],
                "attorneys": [
                    {"docket_id": 123, "attorney_id": 9001, "role": 1},
                    {"docket_id": 123, "attorney_id": 9001, "role": 2},
                    {"docket_id": 999, "attorney_id": 9002, "role": 1},
                ],
            },
            {
                "id": 11,
                "name": "Jane Doe",
                "party_types": [{"docket_id": 123, "name": "Plaintiff"}],
                "attorneys": [{"docket_id": 123, "attorney_id": 9003, "role": 1}],
            },
        ],
        docket_id=123,
    )

    assert result == [
        {
            "defendant_name": "Tacoma Hotel Motel LLC",
            "courtlistener_party_id": 10,
            "courtlistener_attorney_id": 9001,
            "representation_roles": [1, 2],
        }
    ]


def test_fetch_defendants_for_docket_calls_parties_endpoint(monkeypatch) -> None:
    calls = []

    class FakeResponse:
        status_code = 200
        headers = {}

        def raise_for_status(self):
            return None

        def json(self):
            return {
                "next": None,
                "results": [
                    {
                        "name": "Jane Doe",
                        "party_types": [{"docket_id": 123, "name": "Plaintiff"}],
                    },
                    {
                        "name": "Red Roof Inns, Inc.",
                        "party_types": [{"docket_id": 123, "name": "Defendant"}],
                    },
                ],
            }

    def fake_get(*args, **kwargs):
        calls.append((args, kwargs))
        return FakeResponse()

    monkeypatch.setattr("app.etl.courtlistener_cases.requests.get", fake_get)

    defendants = fetch_defendants_for_docket(123, "token")

    assert defendants == ["Red Roof Inns, Inc."]
    assert calls[0][0][0] == "https://www.courtlistener.com/api/rest/v4/parties/"
    assert calls[0][1]["params"] == {
        "docket": 123,
        "filter_nested_results": "True",
    }


def test_fetch_defendants_for_docket_retries_after_rate_limit(monkeypatch) -> None:
    calls = []

    class FakeResponse:
        def __init__(self, status_code, payload=None, headers=None):
            self.status_code = status_code
            self._payload = payload or {}
            self.headers = headers or {}

        def raise_for_status(self):
            if self.status_code >= 400:
                raise AssertionError("unexpected HTTP error")

        def json(self):
            return self._payload

    responses = [
        FakeResponse(429, headers={"Retry-After": "0"}),
        FakeResponse(
            200,
            {
                "next": None,
                "results": [
                    {
                        "name": "Tacoma Hotel Motel LLC",
                        "party_types": [{"docket_id": 123, "name": "Defendant"}],
                    }
                ],
            },
        ),
    ]

    def fake_get(*args, **kwargs):
        calls.append((args, kwargs))
        return responses.pop(0)

    monkeypatch.setattr("app.etl.courtlistener_cases.requests.get", fake_get)

    defendants = fetch_defendants_for_docket(
        123,
        "token",
        max_retries=1,
        retry_backoff_seconds=0,
    )

    assert len(calls) == 2
    assert defendants == ["Tacoma Hotel Motel LLC"]


def test_fetch_defendants_for_docket_returns_empty_after_timeout_retries(monkeypatch) -> None:
    calls = []

    def fake_get(*args, **kwargs):
        calls.append((args, kwargs))
        raise TimeoutError("network stalled")

    monkeypatch.setattr("app.etl.courtlistener_cases.requests.get", fake_get)

    defendants = fetch_defendants_for_docket(
        123,
        "token",
        max_retries=1,
        retry_backoff_seconds=0,
    )

    assert len(calls) == 2
    assert defendants == []


def test_fetch_defendants_for_docket_defers_huge_retry_after(monkeypatch) -> None:
    calls = []

    class FakeResponse:
        status_code = 429
        headers = {"Retry-After": "9999"}

        def raise_for_status(self):
            raise AssertionError("huge Retry-After should skip without raising")

    def fake_get(*args, **kwargs):
        calls.append((args, kwargs))
        return FakeResponse()

    monkeypatch.setattr("app.etl.courtlistener_cases.requests.get", fake_get)

    with pytest.raises(CourtListenerRateLimitDeferred) as error:
        fetch_defendants_for_docket(
            123,
            "token",
            max_rate_limit_wait_seconds=120,
        )

    assert len(calls) == 1
    assert error.value.wait_seconds == 9999
    assert error.value.endpoint == "parties"


def test_fetch_attorney_for_id_calls_attorneys_endpoint(monkeypatch) -> None:
    calls = []

    class FakeResponse:
        status_code = 200
        headers = {}

        def raise_for_status(self):
            return None

        def json(self):
            return {
                "id": 9001,
                "name": "Gregory S. Latendresse",
                "phone": "(206) 287-1775",
                "email": "glatendresse@example.com",
            }

    def fake_get(*args, **kwargs):
        calls.append((args, kwargs))
        return FakeResponse()

    monkeypatch.setattr("app.etl.courtlistener_cases.requests.get", fake_get)

    attorney = fetch_attorney_for_id(9001, "token")

    assert attorney == {
        "id": 9001,
        "name": "Gregory S. Latendresse",
        "phone": "(206) 287-1775",
        "email": "glatendresse@example.com",
    }
    assert calls[0][0][0] == "https://www.courtlistener.com/api/rest/v4/attorneys/9001/"


def test_enrich_summary_with_defendants_adds_real_party_roles(monkeypatch) -> None:
    monkeypatch.setattr(
        "app.etl.courtlistener_cases.fetch_defendants_for_docket",
        lambda docket_id, token, **kwargs: ["Red Roof Inns, Inc.", "Local Operator LLC"],
    )

    summary = enrich_summary_with_defendants(
        {
            "caseName": "Doe v. Red Roof Inns, Inc.",
            "docketId": 123,
            "possibleDefendants": ["Red Roof Inns, Inc."],
        },
        "token",
    )

    assert summary["defendants"] == ["Red Roof Inns, Inc.", "Local Operator LLC"]
    assert summary["hotelDefendants"] == ["Red Roof Inns, Inc."]


def test_parse_code_section_row_keeps_research_context() -> None:
    reference = parse_code_section_row(
        {
            "Jurisdiction": "California",
            "State Abbrev": "CA",
            "Normalized Category": "SEX_TRAFFICKING",
            "Victim Type": "Minor",
            "Statute Title": "Human trafficking - minor commercial sex",
            "Code Section": "Cal. Penal Code § 236.1(c)",
        }
    )

    assert reference == {
        "jurisdiction": "California",
        "stateAbbrev": "CA",
        "normalizedCategory": "SEX_TRAFFICKING",
        "victimType": "Minor",
        "statuteTitle": "Human trafficking - minor commercial sex",
        "codeSection": "Cal. Penal Code § 236.1(c)",
    }


def test_load_code_section_references_can_include_all_categories(tmp_path: Path) -> None:
    # Uses the real workbook because our XLSX reader is intentionally lightweight.
    references = load_code_section_references(
        "/Users/juanjose/Downloads/commercial_sex_trafficking_penal_code_reference.xlsx",
        include_all_categories=True,
    )

    categories = {reference["normalizedCategory"] for reference in references}

    assert "PROSTITUTION" in categories
    assert len(references) > 111


def test_build_code_section_queries_combines_codes_with_hotel_terms() -> None:
    queries = build_code_section_queries(
        [
            {
                "jurisdiction": "California",
                "stateAbbrev": "CA",
                "normalizedCategory": "SEX_TRAFFICKING",
                "victimType": "Minor",
                "statuteTitle": "Human trafficking - minor commercial sex",
                "codeSection": "Cal. Penal Code § 236.1(c)",
            }
        ],
        search_phrases=("hotel trafficking", "motel trafficking"),
    )

    assert queries == [
        {
            "query": '"Cal. Penal Code § 236.1(c)" "hotel trafficking"',
            "codeSection": "Cal. Penal Code § 236.1(c)",
            "jurisdiction": "California",
            "stateAbbrev": "CA",
            "normalizedCategory": "SEX_TRAFFICKING",
            "victimType": "Minor",
            "statuteTitle": "Human trafficking - minor commercial sex",
            "searchPhrase": "hotel trafficking",
        },
        {
            "query": '"Cal. Penal Code § 236.1(c)" "motel trafficking"',
            "codeSection": "Cal. Penal Code § 236.1(c)",
            "jurisdiction": "California",
            "stateAbbrev": "CA",
            "normalizedCategory": "SEX_TRAFFICKING",
            "victimType": "Minor",
            "statuteTitle": "Human trafficking - minor commercial sex",
            "searchPhrase": "motel trafficking",
        },
    ]


def test_build_code_section_queries_can_search_only_code_sections() -> None:
    queries = build_code_section_queries(
        [
            {
                "jurisdiction": "California",
                "stateAbbrev": "CA",
                "normalizedCategory": "SEX_TRAFFICKING",
                "victimType": "Minor",
                "statuteTitle": "Human trafficking - minor commercial sex",
                "codeSection": "Cal. Penal Code § 236.1(c)",
            }
        ],
        search_phrases=(),
    )

    assert queries == [
        {
            "query": '"Cal. Penal Code § 236.1(c)"',
            "codeSection": "Cal. Penal Code § 236.1(c)",
            "jurisdiction": "California",
            "stateAbbrev": "CA",
            "normalizedCategory": "SEX_TRAFFICKING",
            "victimType": "Minor",
            "statuteTitle": "Human trafficking - minor commercial sex",
            "searchPhrase": "",
        }
    ]


def test_select_query_batch_skips_and_limits_queries() -> None:
    query_specs = [
        {"query": '"code 1"'},
        {"query": '"code 2"'},
        {"query": '"code 3"'},
        {"query": '"code 4"'},
    ]

    assert select_query_batch(query_specs, skip=1, limit=2) == [
        {"query": '"code 2"'},
        {"query": '"code 3"'},
    ]


def test_classify_review_status_marks_unrelated_causes_for_review() -> None:
    summary = {
        "caseName": "Thompson v. Allen",
        "cause": "42:1973 Voting Rights Act",
        "possibleDefendants": ["Allen"],
        "parties": ["State of Alabama", "Wes Allen"],
    }

    assert classify_review_status(summary) == "needs_review"


def test_classify_review_status_marks_trafficking_hotel_cases_likely_relevant() -> None:
    summary = {
        "caseName": "Doe v. Wyndham Hotels and Resorts, Inc.",
        "cause": "Civil Remedies: Sex trafficking of children or TVPRA",
        "possibleDefendants": ["Wyndham Hotels and Resorts, Inc."],
        "parties": ["Jane Doe", "Wyndham Hotels and Resorts, Inc."],
    }

    assert classify_review_status(summary) == "likely_relevant"


def test_normalize_api_token_removes_shell_newlines() -> None:
    assert normalize_api_token(" abc123\n") == "abc123"


def test_search_courtlistener_retries_after_rate_limit(monkeypatch) -> None:
    calls = []

    class FakeResponse:
        def __init__(self, status_code, payload=None, headers=None):
            self.status_code = status_code
            self._payload = payload or {}
            self.headers = headers or {}

        def raise_for_status(self):
            if self.status_code >= 400:
                raise AssertionError("unexpected HTTP error")

        def json(self):
            return self._payload

    responses = [
        FakeResponse(429, headers={"Retry-After": "0"}),
        FakeResponse(200, {"results": [{"caseName": "Doe v. Hotel Example LLC"}]}),
    ]

    def fake_get(*args, **kwargs):
        calls.append((args, kwargs))
        return responses.pop(0)

    monkeypatch.setattr("app.etl.courtlistener_cases.requests.get", fake_get)

    results = search_courtlistener(
        "hotel trafficking",
        "token\n",
        limit=1,
        max_retries=1,
        retry_backoff_seconds=0,
    )

    assert len(calls) == 2
    assert calls[0][1]["headers"]["Authorization"] == "Token token"
    assert results[0]["caseName"] == "Doe v. Hotel Example LLC"


def test_search_courtlistener_retries_after_timeout(monkeypatch) -> None:
    calls = []

    class FakeResponse:
        status_code = 200
        headers = {}

        def raise_for_status(self):
            return None

        def json(self):
            return {"results": [{"caseName": "Doe v. Hotel Timeout LLC"}]}

    def fake_get(*args, **kwargs):
        calls.append((args, kwargs))
        if len(calls) == 1:
            raise TimeoutError("read timed out")
        return FakeResponse()

    monkeypatch.setattr("app.etl.courtlistener_cases.requests.get", fake_get)

    results = search_courtlistener(
        "hotel trafficking",
        "token",
        limit=1,
        max_retries=1,
        retry_backoff_seconds=0,
    )

    assert len(calls) == 2
    assert results[0]["caseName"] == "Doe v. Hotel Timeout LLC"


def test_search_courtlistener_adds_query_context(monkeypatch) -> None:
    class FakeResponse:
        status_code = 200
        headers = {}

        def raise_for_status(self):
            return None

        def json(self):
            return {"results": [{"caseName": "Doe v. Motel TVPRA LLC"}]}

    monkeypatch.setattr(
        "app.etl.courtlistener_cases.requests.get",
        lambda *args, **kwargs: FakeResponse(),
    )

    results = search_courtlistener('"motel" "TVPRA"', "token", limit=1)

    assert results[0]["queryUsed"] == '"motel" "TVPRA"'


def test_search_courtlistener_follows_next_page_until_limit(monkeypatch) -> None:
    calls = []

    class FakeResponse:
        status_code = 200
        headers = {}

        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    responses = [
        FakeResponse(
            {
                "next": "https://www.courtlistener.com/api/rest/v4/search/?cursor=abc",
                "results": [
                    {"caseName": "Case 1"},
                    {"caseName": "Case 2"},
                ],
            }
        ),
        FakeResponse(
            {
                "next": None,
                "results": [
                    {"caseName": "Case 3"},
                    {"caseName": "Case 4"},
                ],
            }
        ),
    ]

    def fake_get(*args, **kwargs):
        calls.append((args, kwargs))
        return responses.pop(0)

    monkeypatch.setattr("app.etl.courtlistener_cases.requests.get", fake_get)

    results = search_courtlistener("hotel TVPRA", "token", limit=3)

    assert [result["caseName"] for result in results] == ["Case 1", "Case 2", "Case 3"]
    assert len(calls) == 2
    assert calls[0][0][0] == "https://www.courtlistener.com/api/rest/v4/search/"
    assert calls[1][0][0] == "https://www.courtlistener.com/api/rest/v4/search/?cursor=abc"
    assert calls[1][1]["params"] is None


def test_search_courtlistener_limit_zero_follows_until_no_next(monkeypatch) -> None:
    calls: list[str] = []

    class FakeResponse:
        status_code = 200
        headers: dict[str, str] = {}

        def __init__(self, payload: dict[str, object]) -> None:
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    responses = [
        FakeResponse(
            {
                "next": "https://www.courtlistener.com/api/rest/v4/search/?cursor=abc",
                "results": [{"caseName": "Case 1"}],
            }
        ),
        FakeResponse({"next": None, "results": [{"caseName": "Case 2"}]}),
    ]

    def fake_get(url, **kwargs):
        calls.append(url)
        return responses.pop(0)

    monkeypatch.setattr("app.etl.courtlistener_cases.requests.get", fake_get)

    results = search_courtlistener('"sex trafficking"', "token", limit=0)

    assert [result["caseName"] for result in results] == ["Case 1", "Case 2"]
    assert calls == [
        "https://www.courtlistener.com/api/rest/v4/search/",
        "https://www.courtlistener.com/api/rest/v4/search/?cursor=abc",
    ]


def test_search_courtlistener_calls_page_callback_before_state_callback(monkeypatch) -> None:
    events: list[str] = []

    class FakeResponse:
        status_code = 200
        headers: dict[str, str] = {}

        def raise_for_status(self):
            return None

        def json(self):
            return {
                "next": None,
                "results": [{"caseName": "Case 1"}],
            }

    monkeypatch.setattr(
        "app.etl.courtlistener_cases.requests.get",
        lambda *args, **kwargs: FakeResponse(),
    )

    search_courtlistener(
        '"sex trafficking"',
        "token",
        limit=0,
        page_callback=lambda page: events.append(f"page:{len(page)}"),
        search_state_callback=lambda state: events.append("state"),
    )

    assert events == ["page:1", "state"]


def test_search_courtlistener_writes_next_url_state(monkeypatch, tmp_path) -> None:
    state_path = tmp_path / "search_state.json"

    class FakeResponse:
        status_code = 200
        headers = {}

        def raise_for_status(self):
            return None

        def json(self):
            return {
                "next": "https://www.courtlistener.com/api/rest/v4/search/?cursor=abc",
                "results": [{"caseName": "Case 1"}],
            }

    monkeypatch.setattr(
        "app.etl.courtlistener_cases.requests.get",
        lambda *args, **kwargs: FakeResponse(),
    )

    results = search_courtlistener(
        '"hotel" "sex trafficking"',
        "token",
        limit=1,
        search_state_path=state_path,
    )

    state = load_search_state(state_path)
    assert results[0]["caseName"] == "Case 1"
    assert state["query"] == '"hotel" "sex trafficking"'
    assert state["nextUrl"] == "https://www.courtlistener.com/api/rest/v4/search/?cursor=abc"
    assert state["completed"] is False


def test_search_courtlistener_can_resume_from_saved_next_url(monkeypatch, tmp_path) -> None:
    state_path = tmp_path / "search_state.json"
    write_search_state(
        state_path,
        {
            "query": '"hotel" "sex trafficking"',
            "resultType": "r",
            "nextUrl": "https://www.courtlistener.com/api/rest/v4/search/?cursor=abc",
            "completed": False,
        },
    )
    calls = []

    class FakeResponse:
        status_code = 200
        headers = {}

        def raise_for_status(self):
            return None

        def json(self):
            return {"next": None, "results": [{"caseName": "Case 2"}]}

    def fake_get(*args, **kwargs):
        calls.append((args, kwargs))
        return FakeResponse()

    monkeypatch.setattr("app.etl.courtlistener_cases.requests.get", fake_get)

    results = search_courtlistener(
        '"hotel" "sex trafficking"',
        "token",
        limit=1,
        search_state_path=state_path,
        resume_search_state=True,
    )

    assert results[0]["caseName"] == "Case 2"
    assert calls[0][0][0] == "https://www.courtlistener.com/api/rest/v4/search/?cursor=abc"
    assert calls[0][1]["params"] is None
    assert load_search_state(state_path)["completed"] is True


def test_search_courtlistener_stops_on_huge_retry_after(monkeypatch) -> None:
    calls = []

    class FakeResponse:
        status_code = 429
        headers = {"Retry-After": "9999"}

        def raise_for_status(self):
            raise AssertionError("huge Retry-After should stop without raising")

    def fake_get(*args, **kwargs):
        calls.append((args, kwargs))
        return FakeResponse()

    monkeypatch.setattr("app.etl.courtlistener_cases.requests.get", fake_get)

    results = search_courtlistener(
        "hotel TVPRA",
        "token",
        max_rate_limit_wait_seconds=120,
    )

    assert len(calls) == 1
    assert results == []


def test_dedupe_case_summaries_merges_match_context() -> None:
    summaries = dedupe_case_summaries(
        [
            {
                "caseName": "Doe v. Hotel Example LLC",
                "districtCode": "caed",
                "caseNumber": "1:24-cv-00001",
                "matchedCodeSection": "Cal. Penal Code § 236.1(c)",
                "queryUsed": '"Cal. Penal Code § 236.1(c)" hotel',
            },
            {
                "caseName": "Doe v. Hotel Example LLC",
                "districtCode": "caed",
                "caseNumber": "1:24-cv-00001",
                "matchedCodeSection": "18 U.S.C. § 1595",
                "queryUsed": '"18 U.S.C. § 1595" hotel',
            },
        ]
    )

    assert summaries == [
        {
            "caseName": "Doe v. Hotel Example LLC",
            "districtCode": "caed",
            "caseNumber": "1:24-cv-00001",
            "matchedCodeSection": "Cal. Penal Code § 236.1(c)",
            "queryUsed": '"Cal. Penal Code § 236.1(c)" hotel',
            "matchedCodeSections": ["Cal. Penal Code § 236.1(c)", "18 U.S.C. § 1595"],
            "queriesUsed": [
                '"Cal. Penal Code § 236.1(c)" hotel',
                '"18 U.S.C. § 1595" hotel',
            ],
        }
    ]


def test_search_code_section_queries_can_include_real_defendants(monkeypatch) -> None:
    monkeypatch.setattr(
        "app.etl.courtlistener_cases.search_courtlistener",
        lambda *args, **kwargs: [
            {
                "caseName": "Doe v. Red Roof Inns, Inc.",
                "docketId": 123,
                "possibleDefendants": ["Red Roof Inns, Inc."],
            }
        ],
    )
    monkeypatch.setattr(
        "app.etl.courtlistener_cases.fetch_defendants_for_docket",
        lambda docket_id, token, **kwargs: ["Red Roof Inns, Inc."],
    )

    summaries = search_code_section_queries(
        [
            {
                "query": '"TVPRA" "hotel trafficking"',
                "codeSection": "TVPRA",
                "jurisdiction": "Federal",
                "stateAbbrev": "US",
                "normalizedCategory": "TVPRA_CIVIL",
                "victimType": "Adult/Minor",
                "statuteTitle": "Trafficking Victims Protection Reauthorization Act",
            }
        ],
        "token",
        include_parties=True,
    )

    assert summaries[0]["defendants"] == ["Red Roof Inns, Inc."]
    assert summaries[0]["hotelDefendants"] == ["Red Roof Inns, Inc."]


def test_write_json_output_saves_pretty_json(tmp_path: Path) -> None:
    output_path = tmp_path / "courtlistener_hotel_cases.json"

    write_json_output(
        [
            {
                "caseName": "A.H. v. Tacoma Hotel Motel LLC",
                "district": "District Court, W.D. Washington",
                "districtCode": "wawd",
            }
        ],
        output_path,
    )

    assert json.loads(output_path.read_text()) == [
        {
            "caseName": "A.H. v. Tacoma Hotel Motel LLC",
            "district": "District Court, W.D. Washington",
            "districtCode": "wawd",
        }
    ]


def test_hotel_case_db_record_maps_summary_fields() -> None:
    summary = {
        "caseName": "A.H. v. Tacoma Hotel Motel LLC",
        "dateFiled": "2024-08-28",
        "dateFinished": None,
        "district": "District Court, W.D. Washington",
        "districtCode": "wawd",
        "caseNumber": "3:24-cv-05710",
        "docketId": 69106897,
        "cause": "18:1595 Civil Remedies: Sex trafficking of children or TVPRA",
        "url": "https://www.courtlistener.com/docket/69106897/ah-v-tacoma-hotel-motel-llc/",
        "reviewStatus": "likely_relevant",
    }

    assert hotel_case_db_record(summary) == {
        "courtlistener_docket_id": 69106897,
        "case_name": "A.H. v. Tacoma Hotel Motel LLC",
        "date_filed": "2024-08-28",
        "date_finished": None,
        "district": "District Court, W.D. Washington",
        "district_code": "wawd",
        "case_number": "3:24-cv-05710",
        "cause": "18:1595 Civil Remedies: Sex trafficking of children or TVPRA",
        "courtlistener_url": "https://www.courtlistener.com/docket/69106897/ah-v-tacoma-hotel-motel-llc/",
        "party_case_type": "person_vs_entity",
        "review_status": "likely_relevant",
        "related_districts_text": None,
        "plaintiffs": None,
        "plaintiffs_by_district": None,
        "source_payload": summary,
    }


def test_format_related_districts_text_groups_case_numbers_by_district() -> None:
    assert format_related_districts_text(
        [
            {
                "district": "Central District of California",
                "caseNumber": "8:23-01554",
            },
            {
                "district": "Northern District of Georgia",
                "caseNumber": "1:20-cv-05263",
            },
            {
                "district": "Northern District of Georgia",
                "caseNumber": "1:21-cv-04278",
            },
        ]
    ) == (
        "Central District of California (8:23-cv-01554), "
        "Northern District of Georgia (1:20-cv-05263,1:21-cv-04278)"
    )


def test_extract_related_districts_text_from_transfer_description() -> None:
    text = (
        "TRANSFER ORDER -- 53 actions -- Central District of California "
        "(8:23-cv-01554), Eastern District of California (2:22-cv-00672), "
        "Northern District of Georgia (1:20-cv-05263,1:21-cv-04278) "
        "Suggested transferee district: SD Ohio."
    )

    assert extract_related_districts_text(text) == (
        "Central District of California (8:23-cv-01554), "
        "Eastern District of California (2:22-cv-00672), "
        "Northern District of Georgia (1:20-cv-05263,1:21-cv-04278)"
    )


def test_extract_related_districts_text_from_courtlistener_jpml_description() -> None:
    text = (
        "MOTION TO TRANSFER -- 3 Action(s) -- from California Central District Court "
        "(8:23-cv-01554), Ohio Southern District Court "
        "(2:21-cv-04933,2:21-cv-04934) Suggested Transferee Court: S.D. Ohio "
        "Filed by: Plaintiffs J.C., S.C., R.C."
    )

    assert extract_related_districts_text(text) == (
        "Central District of California (8:23-cv-01554), "
        "Southern District of Ohio (2:21-cv-04933,2:21-cv-04934)"
    )


def test_extract_plaintiffs_text_from_filed_by_clause() -> None:
    text = (
        "Central District of California (8:23-cv-01554) "
        "(Filed by: Plaintiffs J.C., S.C., R.C., A.W., L.G, G.P., DOE (A.S.) "
        "(Attachments: # 1 Exhibit))"
    )

    assert extract_plaintiffs_text(text) == (
        "Plaintiffs J.C., S.C., R.C., A.W., L.G., G.P., DOE (A.S.)"
    )


def test_extract_plaintiffs_by_district_pairs_plaintiffs_to_cases_in_order() -> None:
    text = (
        "Central District of California (8:23-cv-01554), "
        "Northern District of Georgia (1:20-cv-05263,1:21-cv-04278) "
        "(Filed by: Plaintiffs J.C., S.C., R.C.)"
    )

    assert extract_plaintiffs_by_district(text) == [
        {
            "district": "Central District of California",
            "caseNumber": "8:23-cv-01554",
            "plaintiff": "J.C.",
        },
        {
            "district": "Northern District of Georgia",
            "caseNumber": "1:20-cv-05263",
            "plaintiff": "S.C.",
        },
        {
            "district": "Northern District of Georgia",
            "caseNumber": "1:21-cv-04278",
            "plaintiff": "R.C.",
        },
    ]


def test_extract_plaintiffs_by_district_with_jpml_district_format() -> None:
    text = (
        "from California Central District Court (8:23-cv-01554), "
        "Ohio Southern District Court (2:21-cv-04933,2:21-cv-04934) "
        "Suggested Transferee Court: S.D. Ohio Filed by: Plaintiffs J.C., S.C., R.C."
    )

    assert extract_plaintiffs_by_district(text) == [
        {
            "district": "Central District of California",
            "caseNumber": "8:23-cv-01554",
            "plaintiff": "J.C.",
        },
        {
            "district": "Southern District of Ohio",
            "caseNumber": "2:21-cv-04933",
            "plaintiff": "S.C.",
        },
        {
            "district": "Southern District of Ohio",
            "caseNumber": "2:21-cv-04934",
            "plaintiff": "R.C.",
        },
    ]


def test_fetch_related_districts_text_for_docket_reads_docket_entries(monkeypatch) -> None:
    calls = []

    class FakeResponse:
        status_code = 200
        headers = {}

        def raise_for_status(self):
            return None

        def json(self):
            return {
                "next": None,
                "results": [
                    {
                        "entry_number": 1,
                        "description": (
                            "Initial transfer motion -- 2 actions -- "
                            "Central District of California (8:23-cv-01554), "
                            "Eastern District of California (2:22-cv-00672)"
                        ),
                    }
                ],
            }

    def fake_get(*args, **kwargs):
        calls.append((args, kwargs))
        return FakeResponse()

    monkeypatch.setattr("app.etl.courtlistener_cases.requests.get", fake_get)

    assert fetch_related_districts_text_for_docket(123, "token") == (
        "Central District of California (8:23-cv-01554), "
        "Eastern District of California (2:22-cv-00672)"
    )
    assert calls[0][0][0] == "https://www.courtlistener.com/api/rest/v4/docket-entries/"
    assert calls[0][1]["params"] == {
        "docket": 123,
        "page_size": 100,
        "order_by": "entry_number",
    }


def test_extract_case_document_records_from_entry_finds_free_complaint_pdf() -> None:
    records = extract_case_document_records_from_entry(
        {
            "id": 901,
            "entry_number": 1,
            "date_filed": "2024-08-28",
            "description": "COMPLAINT against Tacoma Hotel Motel LLC.",
            "recap_documents": [
                {
                    "id": 7001,
                    "document_number": "1",
                    "description": "Complaint",
                    "filepath_local": "/recap/gov.uscourts.wawd.337705/gov.uscourts.wawd.337705.1.0.pdf",
                    "is_available": True,
                }
            ],
        },
        docket_id=123,
    )

    assert records == [
        {
            "courtlistener_docket_id": 123,
            "docket_entry_id": 901,
            "recap_document_id": 7001,
            "entry_number": 1,
            "document_number": "1",
            "document_type": "complaint",
            "document_title": "COMPLAINT against Tacoma Hotel Motel LLC. Complaint",
            "date_filed": "2024-08-28",
            "pdf_url": "https://www.courtlistener.com/recap/gov.uscourts.wawd.337705/gov.uscourts.wawd.337705.1.0.pdf",
            "is_available_free": True,
            "is_purchase_required": False,
            "purchase_url": None,
            "source_payload": {
                "entry": {
                    "id": 901,
                    "entry_number": 1,
                    "date_filed": "2024-08-28",
                    "description": "COMPLAINT against Tacoma Hotel Motel LLC.",
                },
                "recap_document": {
                    "id": 7001,
                    "document_number": "1",
                    "description": "Complaint",
                    "filepath_local": "/recap/gov.uscourts.wawd.337705/gov.uscourts.wawd.337705.1.0.pdf",
                    "is_available": True,
                },
            },
        }
    ]


def test_extract_case_document_records_from_entry_marks_30b6_purchase_required() -> None:
    records = extract_case_document_records_from_entry(
        {
            "id": 902,
            "entry_number": 44,
            "date_filed": "2025-02-10",
            "description": "Notice of Rule 30(b)(6) deposition of corporate representative",
            "recap_documents": [
                {
                    "id": 7002,
                    "document_number": "44",
                    "description": "Notice of Rule 30(b)(6) deposition",
                    "pacer_doc_id": "123456",
                    "is_available": False,
                }
            ],
        },
        docket_id=123,
    )

    assert records[0]["document_type"] == "rule_30_b_6"
    assert records[0]["pdf_url"] is None
    assert records[0]["is_available_free"] is False
    assert records[0]["is_purchase_required"] is True


def test_extract_case_document_records_from_entry_ignores_answer_to_complaint() -> None:
    records = extract_case_document_records_from_entry(
        {
            "id": 903,
            "entry_number": 7,
            "date_filed": "2024-10-21",
            "description": "ANSWER to 1 Complaint, by Tacoma Hotel Motel LLC.",
            "recap_documents": [
                {
                    "id": 7003,
                    "document_number": "7",
                    "description": "Answer to Complaint",
                    "pacer_doc_id": "123457",
                    "is_available": False,
                }
            ],
        },
        docket_id=123,
    )

    assert records == []


def test_extract_case_document_records_from_entry_ignores_complaint_attachments() -> None:
    records = extract_case_document_records_from_entry(
        {
            "id": 904,
            "entry_number": 1,
            "date_filed": "2026-05-21",
            "description": "COMPLAINT with Jury Demand filed by H.A.",
            "recap_documents": [
                {
                    "id": 7004,
                    "document_number": "1",
                    "attachment_number": 1,
                    "description": "Civil Cover Sheet",
                    "filepath_local": "recap/example.1.1.pdf",
                    "is_available": True,
                }
            ],
        },
        docket_id=123,
    )

    assert records == []


def test_extract_case_document_records_from_entry_ignores_plain_text_only_mentions() -> None:
    records = extract_case_document_records_from_entry(
        {
            "id": 905,
            "entry_number": 5,
            "date_filed": "2026-05-22",
            "description": "MOTION for Protective Order",
            "recap_documents": [
                {
                    "id": 7005,
                    "document_number": "5",
                    "description": "Motion for Protective Order",
                    "plain_text": "This motion relates to the complaint.",
                    "filepath_local": "recap/example.5.0.pdf",
                    "is_available": True,
                }
            ],
        },
        docket_id=123,
    )

    assert records == []


def test_extract_case_document_records_from_entry_ignores_order_referencing_complaint() -> None:
    records = extract_case_document_records_from_entry(
        {
            "id": 906,
            "entry_number": 15,
            "date_filed": "2026-06-10",
            "description": "ORDER. Defendants must respond to the complaint by 6/30/2026.",
            "recap_documents": [
                {
                    "id": 7006,
                    "document_number": "15",
                    "description": "Order",
                    "filepath_local": "recap/example.15.0.pdf",
                    "is_available": True,
                }
            ],
        },
        docket_id=123,
    )

    assert records == []


def test_extract_case_document_records_from_entry_keeps_amended_complaint() -> None:
    records = extract_case_document_records_from_entry(
        {
            "id": 907,
            "entry_number": 39,
            "date_filed": "2026-06-11",
            "description": "AMENDED COMPLAINT FOR DAMAGES AND INJURIES against All Defendants.",
            "recap_documents": [
                {
                    "id": 7007,
                    "document_number": "39",
                    "description": "Amended Complaint",
                    "filepath_local": "recap/example.39.0.pdf",
                    "is_available": True,
                }
            ],
        },
        docket_id=123,
    )

    assert len(records) == 1
    assert records[0]["document_type"] == "complaint"


def test_hotel_case_db_record_classifies_when_review_status_missing() -> None:
    summary = {
        "caseName": "A.H. v. Tacoma Hotel Motel LLC",
        "dateFiled": "2024-08-28",
        "district": "District Court, W.D. Washington",
        "districtCode": "wawd",
        "caseNumber": "3:24-cv-05710",
        "docketId": 69106897,
        "cause": "18:1595 Civil Remedies: Sex trafficking of children or TVPRA",
        "url": "https://www.courtlistener.com/docket/69106897/ah-v-tacoma-hotel-motel-llc/",
        "defendants": ["Tacoma Hotel Motel LLC"],
    }

    assert hotel_case_db_record(summary)["review_status"] == "likely_relevant"


def test_hotel_case_defendant_records_prefers_real_defendants() -> None:
    summary = {
        "defendants": ["Tacoma Hotel Motel LLC", "Jane Doe LLC"],
        "possibleDefendants": ["Possible Guess LLC"],
        "hotelDefendants": ["Tacoma Hotel Motel LLC"],
    }

    assert hotel_case_defendant_records(summary) == [
        {
            "name": "Tacoma Hotel Motel LLC",
            "is_hotel_defendant": True,
            "source": "courtlistener_parties",
        },
        {
            "name": "Jane Doe LLC",
            "is_hotel_defendant": False,
            "source": "courtlistener_parties",
        },
    ]


def test_should_replace_existing_defendants_keeps_parties_over_search_result() -> None:
    assert not should_replace_existing_defendants(
        {"possibleDefendants": ["Red Roof Inns, Inc."]},
        has_existing_party_defendants=True,
    )


def test_should_replace_existing_defendants_allows_real_parties() -> None:
    assert should_replace_existing_defendants(
        {"defendants": ["Red Roof Inns, Inc.", "RRI West Management, LLC"]},
        has_existing_party_defendants=True,
    )


def test_should_replace_existing_defendants_allows_search_result_when_no_parties_exist() -> None:
    assert should_replace_existing_defendants(
        {"possibleDefendants": ["Red Roof Inns, Inc."]},
        has_existing_party_defendants=False,
    )


def test_case_summary_with_real_defendants_updates_review_status_and_hotel_names() -> None:
    summary = {
        "caseName": "Doe v. G6 Hospitality LLC",
        "docketId": 123,
        "cause": "18:1595 Civil Remedies: Sex trafficking of children or TVPRA",
        "possibleDefendants": ["G6 Hospitality LLC"],
        "queryUsed": '"hotel" "TVPRA"',
    }

    enriched = case_summary_with_real_defendants(
        summary,
        ["Jane Doe", "G6 Hospitality, LLC", "Local Operator LLC"],
    )

    assert enriched["defendants"] == [
        "Jane Doe",
        "G6 Hospitality, LLC",
        "Local Operator LLC",
    ]
    assert enriched["hotelDefendants"] == ["G6 Hospitality, LLC"]
    assert enriched["reviewStatus"] == "likely_relevant"
    assert enriched["queryUsed"] == '"hotel" "TVPRA"'


def test_update_existing_party_case_type_for_case_accepts_dict_rows() -> None:
    class FakeCursor:
        def __init__(self) -> None:
            self.calls = []

        def execute(self, sql, params=None):
            self.calls.append((sql, params))

        def fetchall(self):
            return [{"name": "United States Judicial Panel on Multidistrict Litigation"}]

    cursor = FakeCursor()

    party_case_type = update_existing_party_case_type_for_case(
        cursor,
        case_id=50,
        case_name="In Re: Hotel Industry Sex Trafficking Litigation",
    )

    assert party_case_type == "entity_vs_entity"
    assert cursor.calls[-1][1] == ("entity_vs_entity", 50)


def test_needed_enrichment_job_types_only_returns_missing_work() -> None:
    jobs = needed_enrichment_job_types(
        {
            "case_name": "A.H. v. Tacoma Hotel Motel LLC",
            "case_number": "3:24-cv-05710",
            "district_code": "wawd",
            "source_payload": {},
            "related_districts_text": None,
            "plaintiffs": None,
            "plaintiffs_by_district": None,
            "has_party_defendants": True,
            "has_attorneys": False,
            "has_documents": True,
        }
    )

    assert jobs == ["attorneys", "party_case_type"]


def test_needed_enrichment_job_types_skips_no_detail_markers() -> None:
    jobs = needed_enrichment_job_types(
        {
            "case_name": "In Re: Hotel Industry Sex Trafficking Litigation",
            "case_number": "MDL No. 3104",
            "district_code": "jpml",
            "source_payload": {
                "courtlistenerPartiesNoDefendantsAt": "attempted",
                "courtlistenerCaseDocumentsNoDetailsAt": "attempted",
                "courtlistenerRelatedFilingNoDetailsAt": "attempted",
            },
            "related_districts_text": None,
            "plaintiffs": None,
            "plaintiffs_by_district": None,
            "has_party_defendants": False,
            "has_attorneys": False,
            "has_documents": False,
        }
    )

    assert jobs == ["party_case_type"]


def test_bulk_docket_summary_from_row_maps_relevant_docket() -> None:
    summary = bulk_docket_summary_from_row(
        {
            "id": "69106897",
            "case_name": "A.H. v. Tacoma Hotel Motel LLC",
            "case_name_full": "A.H. v. Tacoma Hotel Motel LLC",
            "date_filed": "2024-08-28",
            "date_terminated": "2025-01-02",
            "court_id": "wawd",
            "docket_number": "3:24-cv-05710",
            "cause": "18:1595 Civil Remedies: Sex trafficking of children or TVPRA",
            "nature_of_suit": "Other Statutory Actions",
        }
    )

    assert summary == {
        "caseName": "A.H. v. Tacoma Hotel Motel LLC",
        "dateFiled": "2024-08-28",
        "district": "wawd",
        "districtCode": "wawd",
        "caseNumber": "3:24-cv-05710",
        "docketId": 69106897,
        "cause": "18:1595 Civil Remedies: Sex trafficking of children or TVPRA",
        "dateFinished": "2025-01-02",
        "possibleDefendants": ["Tacoma Hotel Motel LLC"],
        "parties": [],
        "url": "https://www.courtlistener.com/docket/69106897/",
        "queryUsed": "bulk:dockets",
        "matchedCategory": "BULK_DOCKET_DISCOVERY",
        "reviewStatus": "likely_relevant",
        "source": "courtlistener_bulk_dockets",
    }


def test_discover_bulk_docket_candidates_filters_csv_file(tmp_path) -> None:
    csv_path = tmp_path / "dockets.csv"
    csv_path.write_text(
        "\n".join(
            [
                "id,case_name,case_name_full,date_filed,date_terminated,court_id,docket_number,cause,nature_of_suit",
                "1,A.H. v. Tacoma Hotel Motel LLC,A.H. v. Tacoma Hotel Motel LLC,2024-08-28,,wawd,3:24-cv-05710,18:1595 Civil Remedies: TVPRA,Other",
                "2,Smith v. Jones,Smith v. Jones,2024-01-01,,cand,1:24-cv-00001,Contract,Contract",
                "3,Doe v. Motel 6 Operating LP,Doe v. Motel 6 Operating LP,2023-05-01,,cacd,2:23-cv-00002,Sex trafficking of children,Other",
            ]
        )
        + "\n"
    )

    candidates = discover_bulk_docket_candidates(csv_path, limit=10)

    assert [candidate["docketId"] for candidate in candidates] == [1, 3]


def test_discover_bulk_docket_candidates_can_skip_previous_candidate_batches(tmp_path) -> None:
    csv_path = tmp_path / "dockets.csv"
    csv_path.write_text(
        "\n".join(
            [
                "id,case_name,case_name_full,date_filed,date_terminated,court_id,docket_number,cause,nature_of_suit",
                "1,A.H. v. Tacoma Hotel Motel LLC,A.H. v. Tacoma Hotel Motel LLC,2024-08-28,,wawd,3:24-cv-05710,18:1595 Civil Remedies: TVPRA,Other",
                "2,Smith v. Jones,Smith v. Jones,2024-01-01,,cand,1:24-cv-00001,Contract,Contract",
                "3,Doe v. Motel 6 Operating LP,Doe v. Motel 6 Operating LP,2023-05-01,,cacd,2:23-cv-00002,Sex trafficking of children,Other",
                "4,Roe v. Red Roof Inns,Roe v. Red Roof Inns,2022-05-01,,ohsd,2:22-cv-00002,18:1595 Civil Remedies,Other",
            ]
        )
        + "\n"
    )

    candidates = discover_bulk_docket_candidates(
        csv_path,
        limit=2,
        skip_candidates=1,
    )

    assert [candidate["docketId"] for candidate in candidates] == [3, 4]


def test_discover_bulk_docket_candidates_trafficking_mode_keeps_non_hotel_cases(tmp_path) -> None:
    csv_path = tmp_path / "dockets.csv"
    csv_path.write_text(
        "\n".join(
            [
                "id,case_name,case_name_full,date_filed,date_terminated,court_id,docket_number,cause,nature_of_suit",
                "1,Jane Doe v. Unknown Business,Jane Doe v. Unknown Business,2024-08-28,,wawd,3:24-cv-05710,18:1595 Civil Remedies: TVPRA,Other",
                "2,Smith v. Jones,Smith v. Jones,2024-01-01,,cand,1:24-cv-00001,Contract,Contract",
            ]
        )
        + "\n"
    )

    candidates = discover_bulk_docket_candidates(
        csv_path,
        limit=10,
        discovery_mode="trafficking",
    )

    assert [candidate["docketId"] for candidate in candidates] == [1]


def test_bulk_code_section_matches_finds_code_in_docket_metadata() -> None:
    matches = bulk_code_section_matches(
        {
            "case_name": "Commonwealth v. Smith",
            "case_name_full": "Commonwealth v. Smith",
            "cause": "Ky. Rev. Stat. §§ 529.040 to 529.060 trafficking charge",
            "nature_of_suit": "",
        },
        [
            {
                "jurisdiction": "Kentucky",
                "stateAbbrev": "KY",
                "normalizedCategory": "SEX_TRAFFICKING",
                "victimType": "Adult/Minor",
                "statuteTitle": "Human trafficking",
                "codeSection": "Ky. Rev. Stat. §§ 529.040 to 529.060",
            }
        ],
    )

    assert matches == [
        {
            "jurisdiction": "Kentucky",
            "stateAbbrev": "KY",
            "normalizedCategory": "SEX_TRAFFICKING",
            "victimType": "Adult/Minor",
            "statuteTitle": "Human trafficking",
            "codeSection": "Ky. Rev. Stat. §§ 529.040 to 529.060",
        }
    ]


def test_prepare_bulk_code_section_references_normalizes_once() -> None:
    prepared = prepare_bulk_code_section_references(
        [
            {
                "jurisdiction": "Kentucky",
                "stateAbbrev": "KY",
                "normalizedCategory": "SEX_TRAFFICKING",
                "victimType": "Adult/Minor",
                "statuteTitle": "Human trafficking",
                "codeSection": "Ky. Rev. Stat. §§ 529.040 to 529.060",
            }
        ]
    )

    assert prepared[0]["bulkNormalizedCodeSection"] == (
        "ky rev stat sections 529 040 to 529 060"
    )


def test_discover_bulk_docket_candidates_code_section_mode_uses_references(tmp_path) -> None:
    csv_path = tmp_path / "dockets.csv"
    csv_path.write_text(
        "\n".join(
            [
                "id,case_name,case_name_full,date_filed,date_terminated,court_id,docket_number,cause,nature_of_suit",
                "1,Commonwealth v. Smith,Commonwealth v. Smith,2024-08-28,,kyed,3:24-cr-05710,Ky. Rev. Stat. §§ 529.040 to 529.060 trafficking charge,Criminal",
                "2,Smith v. Jones,Smith v. Jones,2024-01-01,,cand,1:24-cv-00001,Contract,Contract",
            ]
        )
        + "\n"
    )

    candidates = discover_bulk_docket_candidates(
        csv_path,
        limit=10,
        discovery_mode="code_sections",
        code_section_references=[
            {
                "jurisdiction": "Kentucky",
                "stateAbbrev": "KY",
                "normalizedCategory": "SEX_TRAFFICKING",
                "victimType": "Adult/Minor",
                "statuteTitle": "Human trafficking",
                "codeSection": "Ky. Rev. Stat. §§ 529.040 to 529.060",
            }
        ],
    )

    assert [candidate["docketId"] for candidate in candidates] == [1]
    assert candidates[0]["matchedCodeSections"] == [
        "Ky. Rev. Stat. §§ 529.040 to 529.060"
    ]
    assert candidates[0]["matchedJurisdiction"] == "Kentucky"


def test_bulk_comprehensive_mode_does_not_keep_hotel_only_noise() -> None:
    assert not bulk_docket_is_relevant(
        {
            "case_name": "Minnie Louise Culpepper",
            "case_name_full": "Minnie Louise Culpepper",
            "cause": "",
            "nature_of_suit": "",
        },
        discovery_mode="comprehensive",
    )


def test_bulk_comprehensive_mode_keeps_code_section_matches_without_hotel_term() -> None:
    assert bulk_docket_is_relevant(
        {
            "case_name": "Commonwealth v. Smith",
            "case_name_full": "Commonwealth v. Smith",
            "cause": "Ky. Rev. Stat. §§ 529.040 to 529.060",
            "nature_of_suit": "",
        },
        discovery_mode="comprehensive",
        code_section_matches=[
            {
                "codeSection": "Ky. Rev. Stat. §§ 529.040 to 529.060",
            }
        ],
    )


def test_has_trafficking_signal_ignores_1595_inside_tracking_numbers() -> None:
    assert not has_trafficking_signal(
        "United States v. Express Mail Parcel Label Number EI 159516137 US"
    )
    assert has_trafficking_signal("18:1595 Civil Remedies")
    assert has_trafficking_signal("18 U.S.C. § 1591 sex trafficking")


def test_normalize_defendant_name_removes_legal_suffixes_and_punctuation() -> None:
    assert normalize_defendant_name("G6 Hospitality, LLC") == "g6 hospitality"
    assert normalize_defendant_name("Motel 6 Operating L.P.") == "motel 6 operating"
    assert normalize_defendant_name("Wyndham Hotels & Resorts, Inc.") == (
        "wyndham hotels and resorts"
    )


def test_defendant_normalization_record_suggests_known_hotel_brands() -> None:
    assert defendant_normalization_record("G6 Hospitality, LLC") == {
        "original_name": "G6 Hospitality, LLC",
        "normalized_name": "g6 hospitality",
        "suggested_canonical_name": "G6 Hospitality / Motel 6",
        "confidence": 0.9,
        "review_status": "suggested",
        "match_reason": "known_brand:g6 hospitality",
    }


def test_defendant_normalization_record_keeps_unknown_names_for_review() -> None:
    assert defendant_normalization_record("Tacoma Hotel Motel LLC") == {
        "original_name": "Tacoma Hotel Motel LLC",
        "normalized_name": "tacoma hotel motel",
        "suggested_canonical_name": "Tacoma Hotel Motel",
        "confidence": 0.5,
        "review_status": "suggested",
        "match_reason": "normalized_name",
    }


def test_hotel_case_match_records_preserve_query_context() -> None:
    summary = {
        "matchedCodeSections": ["TVPRA", "18 U.S.C. § 1595"],
        "queriesUsed": ['"hotel" "TVPRA"'],
        "matchedCategory": "TVPRA_CIVIL",
        "matchedJurisdiction": "Federal",
        "matchedStateAbbrev": "US",
        "matchedVictimType": "Adult/Minor",
        "matchedStatuteTitle": "Civil remedy for trafficking victims",
    }

    assert hotel_case_match_records(summary) == [
        {
            "matched_code_section": "TVPRA",
            "matched_category": "TVPRA_CIVIL",
            "matched_jurisdiction": "Federal",
            "matched_state_abbrev": "US",
            "matched_victim_type": "Adult/Minor",
            "matched_statute_title": "Civil remedy for trafficking victims",
            "query_used": '"hotel" "TVPRA"',
        },
        {
            "matched_code_section": "18 U.S.C. § 1595",
            "matched_category": "TVPRA_CIVIL",
            "matched_jurisdiction": "Federal",
            "matched_state_abbrev": "US",
            "matched_victim_type": "Adult/Minor",
            "matched_statute_title": "Civil remedy for trafficking victims",
            "query_used": '"hotel" "TVPRA"',
        },
    ]


def test_hotel_case_match_records_preserve_simple_query_without_code_section() -> None:
    summary = {
        "queryUsed": '"motel" "TVPRA"',
    }

    assert hotel_case_match_records(summary) == [
        {
            "matched_code_section": None,
            "matched_category": None,
            "matched_jurisdiction": None,
            "matched_state_abbrev": None,
            "matched_victim_type": None,
            "matched_statute_title": None,
            "query_used": '"motel" "TVPRA"',
        }
    ]
