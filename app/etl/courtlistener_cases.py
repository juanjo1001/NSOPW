"""CourtListener/RECAP case search helpers for hotel trafficking research."""

from __future__ import annotations

import argparse
import bz2
import csv
from contextlib import contextmanager
import io
import json
import os
import re
import sys
from pathlib import Path
from time import sleep
from xml.etree import ElementTree
from zipfile import ZipFile
from collections.abc import Iterable
from typing import Any

import requests


COURTLISTENER_BASE_URL = "https://www.courtlistener.com"
COURTLISTENER_SEARCH_URL = f"{COURTLISTENER_BASE_URL}/api/rest/v4/search/"
COURTLISTENER_PARTIES_URL = f"{COURTLISTENER_BASE_URL}/api/rest/v4/parties/"
COURTLISTENER_DOCKET_ENTRIES_URL = f"{COURTLISTENER_BASE_URL}/api/rest/v4/docket-entries/"
COURTLISTENER_ATTORNEYS_URL = f"{COURTLISTENER_BASE_URL}/api/rest/v4/attorneys/"


class CourtListenerRateLimitDeferred(RuntimeError):
    """Raised when CourtListener asks us to wait longer than this run allows."""

    def __init__(self, *, endpoint: str, wait_seconds: float, identifier: str) -> None:
        self.endpoint = endpoint
        self.wait_seconds = wait_seconds
        self.identifier = identifier
        super().__init__(
            f"CourtListener {endpoint} requested retry after {wait_seconds:g}s for {identifier}"
        )


ENRICHMENT_JOB_TYPES = (
    "defendants",
    "attorneys",
    "documents",
    "related_districts",
    "party_case_type",
)

BULK_DISCOVERY_MODES = (
    "strict",
    "trafficking",
    "hotel",
    "broad",
    "code_sections",
    "comprehensive",
)

HOTEL_TERMS = (
    "best western",
    "candlewood",
    "choice hotels",
    "comfort inn",
    "days inn",
    "econo lodge",
    "fairfield inn",
    "hampton inn",
    "hilton",
    "holiday inn",
    "hotel",
    "hotels",
    "hyatt",
    "ihg",
    "inn",
    "la quinta",
    "marriott",
    "motel",
    "motel 6",
    "oyo",
    "quality inn",
    "ramada",
    "red roof",
    "residence inn",
    "super 8",
    "wyndham",
)

LEGAL_ENTITY_TERMS = (
    "llc",
    "l l c",
    "inc",
    "incorporated",
    "corp",
    "corporation",
    "co",
    "company",
    "ltd",
    "limited",
    "lp",
    "l p",
    "llp",
    "l l p",
    "pllc",
)

KNOWN_DEFENDANT_BRANDS = (
    ("g6 hospitality", "G6 Hospitality / Motel 6"),
    ("motel 6", "G6 Hospitality / Motel 6"),
    ("wyndham", "Wyndham"),
    ("choice hotels", "Choice Hotels"),
    ("red roof", "Red Roof"),
    ("marriott", "Marriott"),
    ("hilton", "Hilton"),
    ("hyatt", "Hyatt"),
    ("ihg", "IHG / Holiday Inn"),
    ("holiday inn", "IHG / Holiday Inn"),
    ("best western", "Best Western"),
    ("super 8", "Wyndham / Super 8"),
    ("days inn", "Wyndham / Days Inn"),
    ("la quinta", "Wyndham / La Quinta"),
    ("ramada", "Wyndham / Ramada"),
    ("quality inn", "Choice Hotels / Quality Inn"),
    ("comfort inn", "Choice Hotels / Comfort Inn"),
    ("econo lodge", "Choice Hotels / Econo Lodge"),
)

CODE_SECTION_CATEGORIES = (
    "SEX_TRAFFICKING",
    "CSEC",
    "COMPELLING_PROSTITUTION",
    "PROMOTING_PROSTITUTION",
    "BROTHEL",
)

CODE_SECTION_SEARCH_PHRASES = (
    "hotel trafficking",
    "motel trafficking",
    "sex trafficking",
    "human trafficking",
    "TVPRA",
)

FEDERAL_CIVIL_REFERENCES = (
    {
        "jurisdiction": "Federal",
        "stateAbbrev": "US",
        "normalizedCategory": "TVPRA_CIVIL",
        "victimType": "Adult/Minor",
        "statuteTitle": "Civil remedy for trafficking victims",
        "codeSection": "18 U.S.C. § 1595",
    },
    {
        "jurisdiction": "Federal",
        "stateAbbrev": "US",
        "normalizedCategory": "TVPRA_CIVIL",
        "victimType": "Adult/Minor",
        "statuteTitle": "Trafficking Victims Protection Reauthorization Act",
        "codeSection": "TVPRA",
    },
)

XLSX_NS = {
    "main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "rels": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
}

RELEVANT_CAUSE_TERMS = (
    "trafficking",
    "tvpra",
    "1591",
    "1595",
)

RELEVANT_TEXT_TERMS = (
    "human trafficking",
    "sex trafficking",
    "trafficking victims protection",
    "tvpra",
)

LEGAL_TRAFFICKING_CODE_PATTERNS = (
    re.compile(r"\b18\s*:\s*159[15]\b", re.IGNORECASE),
    re.compile(r"\b18\s+u\.?\s*s\.?\s*c\.?\s*(?:§|section)?\s*159[15]\b", re.IGNORECASE),
)


def clean_party_name(value: str | None) -> str:
    if not value:
        return ""

    cleaned = " ".join(value.replace("\n", " ").split())
    cleaned = cleaned.strip(" ,;")

    for suffix in (" et al.", " et al", " etc."):
        if cleaned.lower().endswith(suffix):
            cleaned = cleaned[: -len(suffix)].strip(" ,;")

    return cleaned


def normalize_defendant_name(name: str | None) -> str:
    cleaned = clean_party_name(name).casefold()
    cleaned = re.sub(r"\bl\s*\.?\s*l\s*\.?\s*c\.?\b", " llc ", cleaned)
    cleaned = re.sub(r"\bl\s*\.?\s*l\s*\.?\s*p\.?\b", " llp ", cleaned)
    cleaned = re.sub(r"\bl\s*\.?\s*p\.?\b", " lp ", cleaned)
    cleaned = cleaned.replace("&", " and ")
    cleaned = re.sub(r"[^a-z0-9]+", " ", cleaned)
    words = [
        word
        for word in cleaned.split()
        if word not in LEGAL_ENTITY_TERMS
    ]
    return " ".join(words)


def party_name_looks_like_entity(name: str | None) -> bool:
    cleaned = clean_party_name(name).casefold()
    if not cleaned:
        return False

    normalized = re.sub(r"[^a-z0-9]+", " ", cleaned)
    words = set(normalized.split())
    if words.intersection(LEGAL_ENTITY_TERMS):
        return True

    entity_phrases = (
        "board of education",
        "board of regents",
        "department of",
        "district court",
        "government of",
        "judicial panel",
        "law center",
        "legal services",
        "office of",
        "public schools",
        "school district",
        "state of",
        "united states",
        "u s department",
        "university of",
    )
    if any(phrase in normalized for phrase in entity_phrases):
        return True

    entity_words = {
        "association",
        "bank",
        "center",
        "company",
        "county",
        "corporation",
        "department",
        "enterprises",
        "foundation",
        "franchising",
        "government",
        "hospitality",
        "hotel",
        "hotels",
        "institute",
        "insurance",
        "investment",
        "lodging",
        "management",
        "ministry",
        "motel",
        "panel",
        "properties",
        "resorts",
        "school",
        "services",
        "usa",
        "university",
    }
    return bool(words.intersection(entity_words))


def plaintiff_from_case_name(case_name: str | None) -> str:
    if not case_name:
        return ""

    separators = (" v. ", " vs. ", " versus ")
    lower_case_name = case_name.casefold()
    for separator in separators:
        index = lower_case_name.find(separator)
        if index >= 0:
            return clean_party_name(case_name[:index])

    return clean_party_name(case_name)


def classify_party_case_type(
    case_name: str | None,
    defendants: Iterable[str] | None,
) -> str:
    if clean_party_name(case_name).casefold().startswith(("in re:", "in re ")):
        return "entity_vs_entity"

    plaintiff = plaintiff_from_case_name(case_name)
    plaintiff_is_entity = party_name_looks_like_entity(plaintiff)
    defendant_names = unique_nonempty(str(defendant) for defendant in defendants or [])

    if not defendant_names:
        defendant_names = defendants_from_case_name(case_name)

    has_entity_defendant = any(party_name_looks_like_entity(name) for name in defendant_names)

    if plaintiff_is_entity and has_entity_defendant:
        return "entity_vs_entity"
    if plaintiff_is_entity:
        return "entity_vs_person"
    if has_entity_defendant:
        return "person_vs_entity"
    return "person_vs_person"


def case_looks_like_related_district_candidate(case_record: dict[str, Any]) -> bool:
    source_payload = case_record.get("source_payload") or {}
    source_text = json.dumps(source_payload, ensure_ascii=False).casefold()
    case_name = str(case_record.get("case_name") or "").casefold()
    case_number = str(case_record.get("case_number") or "").casefold()
    district_code = str(case_record.get("district_code") or "").casefold()
    combined_text = " ".join([case_name, case_number, source_text])

    has_related_signal = (
        district_code == "jpml"
        or "mdl" in case_name
        or case_name.startswith("in re:")
        or "mdl" in case_number
        or "transfer" in source_text
    )
    has_hotel_signal = any(
        term in combined_text
        for term in (
            "hotel",
            "motel",
            "inn",
            "wyndham",
            "red roof",
            "g6 hospitality",
            "choice hotels",
        )
    )
    return has_related_signal and has_hotel_signal


def title_from_normalized_name(normalized_name: str) -> str:
    return " ".join(word.upper() if word in {"g6", "ihg"} else word.capitalize() for word in normalized_name.split())


def defendant_normalization_record(name: str) -> dict[str, Any]:
    original_name = clean_party_name(name)
    normalized_name = normalize_defendant_name(original_name)

    for brand_key, canonical_name in KNOWN_DEFENDANT_BRANDS:
        if brand_key in normalized_name:
            return {
                "original_name": original_name,
                "normalized_name": normalized_name,
                "suggested_canonical_name": canonical_name,
                "confidence": 0.9,
                "review_status": "suggested",
                "match_reason": f"known_brand:{brand_key}",
            }

    return {
        "original_name": original_name,
        "normalized_name": normalized_name,
        "suggested_canonical_name": title_from_normalized_name(normalized_name),
        "confidence": 0.5,
        "review_status": "suggested",
        "match_reason": "normalized_name",
    }


def normalize_api_token(token: str | None) -> str:
    return (token or "").strip()


def unique_nonempty(values: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []

    for value in values:
        cleaned = clean_party_name(value)
        key = cleaned.casefold()
        if cleaned and key not in seen:
            seen.add(key)
            result.append(cleaned)

    return result


def format_related_districts_text(associated_cases: Iterable[dict[str, Any]]) -> str | None:
    grouped_cases: dict[str, list[str]] = {}

    for associated_case in associated_cases:
        district = clean_party_name(str(associated_case.get("district") or ""))
        case_number = normalize_related_case_number(
            clean_party_name(str(associated_case.get("caseNumber") or ""))
        )
        if not district or not case_number:
            continue

        grouped_cases.setdefault(district, [])
        if case_number not in grouped_cases[district]:
            grouped_cases[district].append(case_number)

    if not grouped_cases:
        return None

    return ", ".join(
        f"{district} ({','.join(case_numbers)})"
        for district, case_numbers in grouped_cases.items()
    )


def normalize_related_case_number(case_number: str) -> str:
    return re.sub(r"^(\d+:\d{2})-(\d{5})$", r"\1-cv-\2", case_number)


RELATED_DISTRICT_PATTERN = re.compile(
    r"(?P<district>(?:(?:Central|Eastern|Middle|Northern|Southern|Western)\s+)?"
    r"District of [A-Z][A-Za-z .'-]+?)\s*"
    r"\((?P<case_numbers>[^)]*\d+:\d{2}(?:-cv)?-\d{5}[^)]*)\)"
)
JPML_DISTRICT_PATTERN = re.compile(
    r"(?P<state>[A-Z][A-Za-z ]+?)\s+"
    r"(?:(?P<division>Central|Eastern|Middle|Northern|Southern|Western)\s+)?"
    r"District Court\s*"
    r"\((?P<case_numbers>[^)]*\d+:\d{2}(?:-cv)?-\d{5}[^)]*)\)"
)

RELATED_CASE_NUMBER_PATTERN = re.compile(r"\d+:\d{2}(?:-cv)?-\d{5}")
FILED_BY_PLAINTIFFS_PATTERN = re.compile(
    r"(?:Filed by|Presentado por):\s*(?P<plaintiffs>Plaintiffs?|Demandantes?)\s+"
    r"(?P<names>.*?)(?:\s*\(Attachments:|\s*Attachments:|Suggested transferee|Tribunal de Transferencia|$)",
    re.IGNORECASE,
)
PLAINTIFF_INITIAL_PATTERN = re.compile(r"\b[A-Z](?:\.[A-Z])*\.?")
DOE_PLAINTIFF_PATTERN = re.compile(r"^DOE\s*\([^)]+\)", re.IGNORECASE)


def normalize_jpml_district_name(state: str, division: str | None) -> str:
    cleaned_state = clean_party_name(state)
    cleaned_division = clean_party_name(division or "")
    if cleaned_division:
        return f"{cleaned_division} District of {cleaned_state}"
    return f"District of {cleaned_state}"


def parse_related_district_cases(text: str | None) -> list[dict[str, str]]:
    if not text:
        return []

    normalized_text = re.sub(r"\s+", " ", text).strip()
    associated_cases: list[dict[str, str]] = []
    for match in RELATED_DISTRICT_PATTERN.finditer(normalized_text):
        district = match.group("district")
        for case_number in RELATED_CASE_NUMBER_PATTERN.findall(match.group("case_numbers")):
            associated_cases.append(
                {
                    "district": district,
                    "caseNumber": normalize_related_case_number(case_number),
                }
            )

    for match in JPML_DISTRICT_PATTERN.finditer(normalized_text):
        district = normalize_jpml_district_name(
            match.group("state"),
            match.group("division"),
        )
        for case_number in RELATED_CASE_NUMBER_PATTERN.findall(match.group("case_numbers")):
            associated_cases.append(
                {
                    "district": district,
                    "caseNumber": normalize_related_case_number(case_number),
                }
            )

    return associated_cases


def extract_related_districts_text(text: str | None) -> str | None:
    return format_related_districts_text(parse_related_district_cases(text))


def extract_plaintiff_names(text: str | None) -> list[str]:
    if not text:
        return []

    normalized_text = re.sub(r"\s+", " ", text).strip()
    match = FILED_BY_PLAINTIFFS_PATTERN.search(normalized_text)
    if not match:
        return []

    names_text = match.group("names")
    names: list[str] = []
    for raw_name in names_text.split(","):
        cleaned_name = clean_party_name(raw_name)
        if not cleaned_name:
            continue

        doe_match = DOE_PLAINTIFF_PATTERN.match(cleaned_name)
        if doe_match:
            names.append(clean_party_name(doe_match.group(0)).replace("Doe", "DOE"))
            continue

        initial_match = PLAINTIFF_INITIAL_PATTERN.search(cleaned_name)
        if not initial_match:
            continue

        name = initial_match.group(0).rstrip(".") + "."
        if name.upper() not in {"NO.", "II.", "MDL."}:
            names.append(name)

    return unique_nonempty(names)


def extract_plaintiffs_text(text: str | None) -> str | None:
    names = extract_plaintiff_names(text)
    if not names:
        return None

    return f"Plaintiffs {', '.join(names)}"


def extract_plaintiffs_by_district(text: str | None) -> list[dict[str, str]]:
    associated_cases = parse_related_district_cases(text)
    plaintiffs = extract_plaintiff_names(text)
    if not associated_cases or not plaintiffs:
        return []

    records: list[dict[str, str]] = []
    for associated_case, plaintiff in zip(associated_cases, plaintiffs):
        records.append(
            {
                "district": associated_case["district"],
                "caseNumber": associated_case["caseNumber"],
                "plaintiff": plaintiff,
            }
        )
    return records


def docket_entry_texts(entry: dict[str, Any]) -> list[str]:
    texts: list[str] = []
    for key in ("description", "recap_sequence_number"):
        value = entry.get(key)
        if isinstance(value, str):
            texts.append(value)

    recap_documents = entry.get("recap_documents") or []
    if isinstance(recap_documents, list):
        for document in recap_documents:
            if not isinstance(document, dict):
                continue
            for key in ("description", "plain_text", "ocr_status"):
                value = document.get(key)
                if isinstance(value, str):
                    texts.append(value)

    return texts


def classify_case_document_type(text: str) -> str | None:
    normalized = re.sub(r"\s+", " ", text.casefold())
    if any(term in normalized for term in ("30(b)(6)", "30 (b) (6)", "30 b 6", "30(b)6")):
        return "rule_30_b_6"
    if "rule 30" in normalized and "corporate representative" in normalized:
        return "rule_30_b_6"
    if "corporate representative" in normalized and "deposition" in normalized:
        return "rule_30_b_6"
    non_complaint_references = (
        "answer to complaint",
        "answer to ",
        "motion to dismiss complaint",
        "motion to dismiss",
        "response to complaint",
        "reply to complaint",
        "notice of removal",
    )
    complaint_patterns = (
        r"^complaint\b",
        r"^amended complaint\b",
        r"^first amended complaint\b",
        r"^second amended complaint\b",
        r"^third amended complaint\b",
        r"^civil complaint\b",
        r"^class action complaint\b",
    )
    if any(re.search(pattern, normalized) for pattern in complaint_patterns) and not any(
        term in normalized for term in non_complaint_references
    ):
        return "complaint"
    return None


def recap_document_pdf_url(document: dict[str, Any]) -> str | None:
    for key in ("filepath_local", "filepath_ia"):
        value = document.get(key)
        if isinstance(value, str) and value.strip():
            return absolute_courtlistener_url(value.strip())
    return None


def recap_document_purchase_url(document: dict[str, Any]) -> str | None:
    for key in ("pacer_url", "absolute_url", "filepath_pacer"):
        value = document.get(key)
        if isinstance(value, str) and value.strip():
            return absolute_courtlistener_url(value.strip())
    return None


def recap_document_requires_purchase(document: dict[str, Any], pdf_url: str | None) -> bool:
    if pdf_url:
        return False
    is_available = document.get("is_available")
    if is_available is False:
        return True
    return any(document.get(key) for key in ("pacer_doc_id", "pacer_case_id", "document_number"))


def is_recap_document_attachment(document: dict[str, Any]) -> bool:
    attachment_number = document.get("attachment_number")
    return attachment_number not in (None, "", 0, "0")


def compact_docket_entry_payload(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        key: entry[key]
        for key in ("id", "entry_number", "date_filed", "description")
        if key in entry
    }


def extract_case_document_records_from_entry(
    entry: dict[str, Any],
    *,
    docket_id: int,
) -> list[dict[str, Any]]:
    entry_text = clean_party_name(str(entry.get("description") or ""))
    entry_document_type = classify_case_document_type(entry_text)
    records: list[dict[str, Any]] = []
    recap_documents = entry.get("recap_documents") or []

    if not isinstance(recap_documents, list) or not recap_documents:
        if not entry_document_type:
            return []
        return [
            {
                "courtlistener_docket_id": docket_id,
                "docket_entry_id": entry.get("id") if isinstance(entry.get("id"), int) else None,
                "recap_document_id": None,
                "entry_number": entry.get("entry_number"),
                "document_number": None,
                "document_type": entry_document_type,
                "document_title": clean_party_name(str(entry.get("description") or "")),
                "date_filed": entry.get("date_filed") or None,
                "pdf_url": None,
                "is_available_free": False,
                "is_purchase_required": True,
                "purchase_url": None,
                "source_payload": {"entry": compact_docket_entry_payload(entry)},
            }
        ]

    for document in recap_documents:
        if not isinstance(document, dict):
            continue

        document_text = " ".join(
            unique_nonempty(
                [
                    str(entry.get("description") or ""),
                    str(document.get("description") or ""),
                ]
            )
        )
        document_type = classify_case_document_type(document_text) or entry_document_type
        if not document_type:
            continue
        if document_type == "complaint" and is_recap_document_attachment(document):
            continue

        pdf_url = recap_document_pdf_url(document)
        is_purchase_required = recap_document_requires_purchase(document, pdf_url)
        purchase_url = recap_document_purchase_url(document) if is_purchase_required else None
        title = clean_party_name(
            " ".join(
                unique_nonempty(
                    [
                        str(entry.get("description") or ""),
                        str(document.get("description") or ""),
                    ]
                )
            )
        )
        records.append(
            {
                "courtlistener_docket_id": docket_id,
                "docket_entry_id": entry.get("id") if isinstance(entry.get("id"), int) else None,
                "recap_document_id": document.get("id")
                if isinstance(document.get("id"), int)
                else None,
                "entry_number": entry.get("entry_number"),
                "document_number": document.get("document_number") or None,
                "document_type": document_type,
                "document_title": title,
                "date_filed": entry.get("date_filed") or None,
                "pdf_url": pdf_url,
                "is_available_free": pdf_url is not None,
                "is_purchase_required": is_purchase_required,
                "purchase_url": purchase_url,
                "source_payload": {
                    "entry": compact_docket_entry_payload(entry),
                    "recap_document": document,
                },
            }
        )

    return records


def filing_details_from_text(text: str) -> dict[str, Any]:
    return {
        "relatedDistrictsText": extract_related_districts_text(text),
        "plaintiffs": extract_plaintiffs_text(text),
        "plaintiffsByDistrict": extract_plaintiffs_by_district(text),
    }


def fetch_related_filing_details_for_docket(
    docket_id: int,
    token: str,
    *,
    timeout_seconds: float = 30,
    max_retries: int = 3,
    retry_backoff_seconds: float = 60,
    max_rate_limit_wait_seconds: float = 300,
    max_pages: int = 3,
) -> str | None:
    token = normalize_api_token(token)
    url: str | None = COURTLISTENER_DOCKET_ENTRIES_URL
    params: dict[str, Any] | None = {
        "docket": docket_id,
        "page_size": 100,
        "order_by": "entry_number",
    }
    best_details: dict[str, Any] = {}
    pages_seen = 0

    while url and pages_seen < max_pages:
        response = None
        for attempt in range(max_retries + 1):
            try:
                response = requests.get(
                    url,
                    params=params,
                    headers={
                        "Authorization": f"Token {token}",
                        "Accept": "application/json",
                    },
                    timeout=timeout_seconds,
                )
            except (requests.RequestException, TimeoutError) as error:
                if attempt >= max_retries:
                    print(
                        "CourtListener docket entries endpoint failed after retries for "
                        f"docket {docket_id}: {error}",
                        file=sys.stderr,
                    )
                    return best_details

                print(
                    "CourtListener docket entries endpoint timed out. "
                    f"Waiting {retry_backoff_seconds:g}s before retrying docket {docket_id}",
                    file=sys.stderr,
                )
                if retry_backoff_seconds > 0:
                    sleep(retry_backoff_seconds)
                continue

            if response.status_code != 429:
                break

            if attempt >= max_retries:
                break

            retry_after = response.headers.get("Retry-After")
            try:
                wait_seconds = float(retry_after) if retry_after else retry_backoff_seconds
            except ValueError:
                wait_seconds = retry_backoff_seconds

            if wait_seconds > max_rate_limit_wait_seconds:
                print(
                    "CourtListener docket entries endpoint requested a long wait "
                    f"({wait_seconds:g}s) for docket {docket_id}; skipping related districts.",
                    file=sys.stderr,
                )
                raise CourtListenerRateLimitDeferred(
                    endpoint="docket_entries",
                    wait_seconds=wait_seconds,
                    identifier=f"docket {docket_id}",
                )

            print(
                "Rate limited by CourtListener docket entries endpoint. "
                f"Waiting {wait_seconds:g}s before retrying docket {docket_id}",
                file=sys.stderr,
            )
            if wait_seconds > 0:
                sleep(wait_seconds)

        response.raise_for_status()
        payload = response.json()
        pages_seen += 1
        for entry in payload.get("results") or []:
            if not isinstance(entry, dict):
                continue
            for text in docket_entry_texts(entry):
                details = filing_details_from_text(text)
                related_text = details.get("relatedDistrictsText")
                if related_text and (
                    not best_details
                    or len(related_text) > len(str(best_details.get("relatedDistrictsText") or ""))
                ):
                    best_details = details

        url = payload.get("next")
        params = None

    return best_details


def fetch_related_districts_text_for_docket(
    docket_id: int,
    token: str,
    **kwargs: Any,
) -> str | None:
    return fetch_related_filing_details_for_docket(
        docket_id,
        token,
        **kwargs,
    ).get("relatedDistrictsText")


def fetch_case_document_records_for_docket(
    docket_id: int,
    token: str,
    *,
    timeout_seconds: float = 30,
    max_retries: int = 3,
    retry_backoff_seconds: float = 60,
    max_rate_limit_wait_seconds: float = 300,
    max_pages: int = 10,
) -> list[dict[str, Any]]:
    token = normalize_api_token(token)
    url: str | None = COURTLISTENER_DOCKET_ENTRIES_URL
    params: dict[str, Any] | None = {
        "docket": docket_id,
        "page_size": 100,
        "order_by": "entry_number",
    }
    records: list[dict[str, Any]] = []
    pages_seen = 0

    while url and pages_seen < max_pages:
        response = None
        for attempt in range(max_retries + 1):
            try:
                response = requests.get(
                    url,
                    params=params,
                    headers={
                        "Authorization": f"Token {token}",
                        "Accept": "application/json",
                    },
                    timeout=timeout_seconds,
                )
            except (requests.RequestException, TimeoutError) as error:
                if attempt >= max_retries:
                    print(
                        "CourtListener docket entries endpoint failed after retries for "
                        f"docket {docket_id}: {error}",
                        file=sys.stderr,
                    )
                    return records

                print(
                    "CourtListener docket entries endpoint timed out. "
                    f"Waiting {retry_backoff_seconds:g}s before retrying docket {docket_id}",
                    file=sys.stderr,
                )
                if retry_backoff_seconds > 0:
                    sleep(retry_backoff_seconds)
                continue

            if response.status_code != 429:
                break

            if attempt >= max_retries:
                break

            retry_after = response.headers.get("Retry-After")
            try:
                wait_seconds = float(retry_after) if retry_after else retry_backoff_seconds
            except ValueError:
                wait_seconds = retry_backoff_seconds

            if wait_seconds > max_rate_limit_wait_seconds:
                print(
                    "CourtListener docket entries endpoint requested a long wait "
                    f"({wait_seconds:g}s) for docket {docket_id}; skipping documents.",
                    file=sys.stderr,
                )
                raise CourtListenerRateLimitDeferred(
                    endpoint="docket_entries",
                    wait_seconds=wait_seconds,
                    identifier=f"docket {docket_id}",
                )

            print(
                "Rate limited by CourtListener docket entries endpoint. "
                f"Waiting {wait_seconds:g}s before retrying docket {docket_id}",
                file=sys.stderr,
            )
            if wait_seconds > 0:
                sleep(wait_seconds)

        response.raise_for_status()
        payload = response.json()
        pages_seen += 1
        for entry in payload.get("results") or []:
            if isinstance(entry, dict):
                records.extend(
                    extract_case_document_records_from_entry(entry, docket_id=docket_id)
                )

        url = payload.get("next")
        params = None

    return records


def parse_code_section_row(row: dict[str, Any]) -> dict[str, str] | None:
    code_section = clean_party_name(str(row.get("Code Section") or ""))
    if not code_section:
        return None

    return {
        "jurisdiction": clean_party_name(str(row.get("Jurisdiction") or "")),
        "stateAbbrev": clean_party_name(str(row.get("State Abbrev") or "")),
        "normalizedCategory": clean_party_name(str(row.get("Normalized Category") or "")),
        "victimType": clean_party_name(str(row.get("Victim Type") or "")),
        "statuteTitle": clean_party_name(str(row.get("Statute Title") or "")),
        "codeSection": code_section,
    }


def code_section_is_in_scope(
    reference: dict[str, str],
    categories: Iterable[str] = CODE_SECTION_CATEGORIES,
) -> bool:
    allowed = {category.casefold() for category in categories}
    return reference["normalizedCategory"].casefold() in allowed


def build_code_section_queries(
    references: Iterable[dict[str, str]],
    *,
    search_phrases: Iterable[str] = CODE_SECTION_SEARCH_PHRASES,
) -> list[dict[str, str]]:
    queries: list[dict[str, str]] = []
    phrases = list(search_phrases) or [""]
    for reference in references:
        for search_phrase in phrases:
            query = f'"{reference["codeSection"]}"'
            if search_phrase:
                query = f'{query} "{search_phrase}"'
            queries.append(
                {
                    "query": query,
                    "codeSection": reference["codeSection"],
                    "jurisdiction": reference["jurisdiction"],
                    "stateAbbrev": reference["stateAbbrev"],
                    "normalizedCategory": reference["normalizedCategory"],
                    "victimType": reference["victimType"],
                    "statuteTitle": reference["statuteTitle"],
                    "searchPhrase": search_phrase,
                }
            )

    return queries


def select_query_batch(
    query_specs: list[dict[str, str]],
    *,
    skip: int = 0,
    limit: int | None = None,
) -> list[dict[str, str]]:
    start = max(skip, 0)
    if limit is None:
        return query_specs[start:]
    return query_specs[start:start + max(limit, 0)]


def classify_review_status(summary: dict[str, Any]) -> str:
    cause = str(summary.get("cause") or "").casefold()
    case_name = str(summary.get("caseName") or "").casefold()
    defendants = summary.get("defendants") or summary.get("possibleDefendants") or []
    possible_defendants = " ".join(defendants).casefold()
    parties = " ".join(summary.get("parties") or []).casefold()
    combined_text = " ".join([cause, case_name, possible_defendants, parties])

    has_relevant_cause = any(term in cause for term in RELEVANT_CAUSE_TERMS)
    has_relevant_text = any(term in combined_text for term in RELEVANT_TEXT_TERMS)
    has_hotel_defendant = any(
        looks_like_hotel_party(defendant)
        for defendant in defendants
    )

    if has_relevant_cause and (has_hotel_defendant or has_relevant_text):
        return "likely_relevant"
    if has_hotel_defendant and has_relevant_text:
        return "likely_relevant"

    return "needs_review"


def has_trafficking_signal(text: str | None) -> bool:
    text_value = str(text or "")
    folded = text_value.casefold()
    if any(term in folded for term in RELEVANT_TEXT_TERMS):
        return True
    return any(pattern.search(text_value) for pattern in LEGAL_TRAFFICKING_CODE_PATTERNS)


def dedupe_case_summaries(summaries: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    deduped: dict[tuple[str | None, str | None, str | None], dict[str, Any]] = {}

    for summary in summaries:
        key = (
            summary.get("districtCode"),
            summary.get("caseNumber"),
            summary.get("url"),
        )
        existing = deduped.get(key)
        if existing is None:
            existing = dict(summary)
            existing["matchedCodeSections"] = unique_nonempty(
                [str(summary.get("matchedCodeSection") or "")]
            )
            existing["queriesUsed"] = unique_nonempty([str(summary.get("queryUsed") or "")])
            deduped[key] = existing
            continue

        existing["matchedCodeSections"] = unique_nonempty(
            [
                *existing.get("matchedCodeSections", []),
                str(summary.get("matchedCodeSection") or ""),
            ]
        )
        existing["queriesUsed"] = unique_nonempty(
            [
                *existing.get("queriesUsed", []),
                str(summary.get("queryUsed") or ""),
            ]
        )

    return list(deduped.values())


def _xlsx_column_index(cell_ref: str) -> int:
    letters = "".join(character for character in cell_ref if character.isalpha())
    index = 0
    for letter in letters:
        index = index * 26 + ord(letter.upper()) - 64
    return index - 1


def _xlsx_shared_strings(archive: ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in archive.namelist():
        return []

    root = ElementTree.fromstring(archive.read("xl/sharedStrings.xml"))
    shared_strings: list[str] = []
    for item in root.findall("main:si", XLSX_NS):
        text = "".join(
            node.text or "" for node in item.iter(f"{{{XLSX_NS['main']}}}t")
        )
        shared_strings.append(text)
    return shared_strings


def _xlsx_cell_value(cell: ElementTree.Element, shared_strings: list[str]) -> str:
    cell_type = cell.attrib.get("t")
    value = cell.find("main:v", XLSX_NS)
    raw_value = "" if value is None else value.text or ""

    if cell_type == "s" and raw_value:
        return shared_strings[int(raw_value)]
    if cell_type == "inlineStr":
        inline_value = cell.find("main:is/main:t", XLSX_NS)
        return "" if inline_value is None else inline_value.text or ""

    return raw_value


def _xlsx_sheet_paths(archive: ZipFile) -> dict[str, str]:
    workbook = ElementTree.fromstring(archive.read("xl/workbook.xml"))
    rels = ElementTree.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
    targets_by_id = {rel.attrib["Id"]: rel.attrib["Target"] for rel in rels}

    paths: dict[str, str] = {}
    for sheet in workbook.findall("main:sheets/main:sheet", XLSX_NS):
        name = sheet.attrib["name"]
        relationship_id = sheet.attrib[f"{{{XLSX_NS['rels']}}}id"]
        target = targets_by_id[relationship_id]
        paths[name] = f"xl/{target.lstrip('/')}"

    return paths


def read_xlsx_sheet_rows(path: str | Path, sheet_name: str) -> list[dict[str, str]]:
    with ZipFile(path) as archive:
        shared_strings = _xlsx_shared_strings(archive)
        sheet_paths = _xlsx_sheet_paths(archive)
        if sheet_name not in sheet_paths:
            available = ", ".join(sheet_paths)
            raise ValueError(f"Sheet {sheet_name!r} not found. Available sheets: {available}")

        sheet = ElementTree.fromstring(archive.read(sheet_paths[sheet_name]))
        rows: list[list[str]] = []
        for row in sheet.findall("main:sheetData/main:row", XLSX_NS):
            values_by_index: dict[int, str] = {}
            for cell in row.findall("main:c", XLSX_NS):
                cell_ref = cell.attrib.get("r", "A")
                values_by_index[_xlsx_column_index(cell_ref)] = _xlsx_cell_value(
                    cell, shared_strings
                )

            max_index = max(values_by_index.keys(), default=-1)
            rows.append([values_by_index.get(index, "") for index in range(max_index + 1)])

    if not rows:
        return []

    headers = rows[0]
    return [
        {header: values[index] if index < len(values) else "" for index, header in enumerate(headers)}
        for values in rows[1:]
    ]


def load_code_section_references(
    path: str | Path,
    *,
    sheet_names: Iterable[str] = ("State Statutes", "Federal - 18 USC 1591"),
    include_federal_civil: bool = True,
    include_all_categories: bool = False,
) -> list[dict[str, str]]:
    references: list[dict[str, str]] = []
    for sheet_name in sheet_names:
        for row in read_xlsx_sheet_rows(path, sheet_name):
            reference = parse_code_section_row(row)
            if reference and (include_all_categories or code_section_is_in_scope(reference)):
                references.append(reference)

    if include_federal_civil:
        references.extend(dict(reference) for reference in FEDERAL_CIVIL_REFERENCES)

    seen: set[tuple[str, str]] = set()
    unique_references: list[dict[str, str]] = []
    for reference in references:
        key = (reference["stateAbbrev"].casefold(), reference["codeSection"].casefold())
        if key not in seen:
            seen.add(key)
            unique_references.append(reference)

    return unique_references


def defendants_from_case_name(case_name: str | None) -> list[str]:
    if not case_name:
        return []

    separators = (" v. ", " vs. ", " versus ")
    lower_case_name = case_name.casefold()
    for separator in separators:
        index = lower_case_name.find(separator)
        if index >= 0:
            defendants = case_name[index + len(separator) :]
            return unique_nonempty(defendants.split(";"))

    return []


def looks_like_hotel_party(party: str) -> bool:
    party_lower = party.casefold()
    return any(term in party_lower for term in HOTEL_TERMS)


def is_hotel_defendant_name(name: str) -> bool:
    normalized_name = normalize_defendant_name(name)
    return looks_like_hotel_party(name) or any(
        brand_key in normalized_name for brand_key, _canonical_name in KNOWN_DEFENDANT_BRANDS
    )


def extract_possible_defendants(
    case_name: str | None,
    parties: Iterable[str] | None,
) -> list[str]:
    candidates = defendants_from_case_name(case_name)
    candidates.extend(party for party in parties or [] if looks_like_hotel_party(party))
    return unique_nonempty(candidates)


def extract_defendants_from_parties(
    parties: Iterable[dict[str, Any]],
    *,
    docket_id: int | None = None,
) -> list[str]:
    defendants: list[str] = []

    for party in parties:
        party_name = clean_party_name(str(party.get("name") or ""))
        if not party_name:
            continue

        for party_type in party.get("party_types") or []:
            if docket_id is not None and party_type.get("docket_id") != docket_id:
                continue

            role_name = str(party_type.get("name") or "").casefold()
            if "defendant" in role_name:
                defendants.append(party_name)
                break

    return unique_nonempty(defendants)


def party_has_role(party: dict[str, Any], role: str, docket_id: int | None = None) -> bool:
    role_key = role.casefold()
    for party_type in party.get("party_types") or []:
        if docket_id is not None and party_type.get("docket_id") != docket_id:
            continue
        if role_key in str(party_type.get("name") or "").casefold():
            return True
    return False


def extract_defendant_attorney_links(
    parties: Iterable[dict[str, Any]],
    *,
    docket_id: int | None = None,
) -> list[dict[str, Any]]:
    links_by_key: dict[tuple[str, int], dict[str, Any]] = {}

    for party in parties:
        if not party_has_role(party, "defendant", docket_id=docket_id):
            continue

        defendant_name = clean_party_name(str(party.get("name") or ""))
        if not defendant_name:
            continue

        party_id = party.get("id")
        for attorney in party.get("attorneys") or []:
            if docket_id is not None and attorney.get("docket_id") != docket_id:
                continue

            attorney_id = attorney.get("attorney_id")
            if not isinstance(attorney_id, int):
                continue

            key = (defendant_name.casefold(), attorney_id)
            link = links_by_key.setdefault(
                key,
                {
                    "defendant_name": defendant_name,
                    "courtlistener_party_id": party_id if isinstance(party_id, int) else None,
                    "courtlistener_attorney_id": attorney_id,
                    "representation_roles": [],
                },
            )
            role = attorney.get("role")
            if isinstance(role, int) and role not in link["representation_roles"]:
                link["representation_roles"].append(role)

    return list(links_by_key.values())


def fetch_parties_for_docket(
    docket_id: int,
    token: str,
    *,
    timeout_seconds: float = 30,
    max_retries: int = 3,
    retry_backoff_seconds: float = 60,
    max_rate_limit_wait_seconds: float = 300,
) -> list[dict[str, Any]]:
    token = normalize_api_token(token)
    url = COURTLISTENER_PARTIES_URL
    all_parties: list[dict[str, Any]] = []
    params: dict[str, Any] | None = {
        "docket": docket_id,
        "filter_nested_results": "True",
    }

    while url:
        response = None
        for attempt in range(max_retries + 1):
            try:
                response = requests.get(
                    url,
                    params=params,
                    headers={
                        "Authorization": f"Token {token}",
                        "Accept": "application/json",
                    },
                    timeout=timeout_seconds,
                )
            except (requests.RequestException, TimeoutError) as error:
                if attempt >= max_retries:
                    print(
                        "CourtListener parties endpoint failed after retries for "
                        f"docket {docket_id}: {error}",
                        file=sys.stderr,
                    )
                    return all_parties

                print(
                    "CourtListener parties endpoint timed out. "
                    f"Waiting {retry_backoff_seconds:g}s before retrying docket {docket_id}",
                    file=sys.stderr,
                )
                if retry_backoff_seconds > 0:
                    sleep(retry_backoff_seconds)
                continue

            if response.status_code != 429:
                break

            if attempt >= max_retries:
                break

            retry_after = response.headers.get("Retry-After")
            try:
                wait_seconds = float(retry_after) if retry_after else retry_backoff_seconds
            except ValueError:
                wait_seconds = retry_backoff_seconds

            if wait_seconds > max_rate_limit_wait_seconds:
                print(
                    "CourtListener parties endpoint requested a long wait "
                    f"({wait_seconds:g}s) for docket {docket_id}; skipping defendants.",
                    file=sys.stderr,
                )
                raise CourtListenerRateLimitDeferred(
                    endpoint="parties",
                    wait_seconds=wait_seconds,
                    identifier=f"docket {docket_id}",
                )

            print(
                "Rate limited by CourtListener parties endpoint. "
                f"Waiting {wait_seconds:g}s before retrying docket {docket_id}",
                file=sys.stderr,
            )
            if wait_seconds > 0:
                sleep(wait_seconds)

        response.raise_for_status()
        payload = response.json()
        all_parties.extend(payload.get("results") or [])
        url = payload.get("next")
        params = None

    return all_parties


def fetch_defendants_for_docket(
    docket_id: int,
    token: str,
    *,
    timeout_seconds: float = 30,
    max_retries: int = 3,
    retry_backoff_seconds: float = 60,
    max_rate_limit_wait_seconds: float = 300,
) -> list[str]:
    all_parties = fetch_parties_for_docket(
        docket_id,
        token,
        timeout_seconds=timeout_seconds,
        max_retries=max_retries,
        retry_backoff_seconds=retry_backoff_seconds,
        max_rate_limit_wait_seconds=max_rate_limit_wait_seconds,
    )
    return extract_defendants_from_parties(all_parties, docket_id=docket_id)


def fetch_attorney_for_id(
    attorney_id: int,
    token: str,
    *,
    timeout_seconds: float = 30,
    max_retries: int = 3,
    retry_backoff_seconds: float = 60,
    max_rate_limit_wait_seconds: float = 300,
) -> dict[str, Any] | None:
    token = normalize_api_token(token)
    url = f"{COURTLISTENER_ATTORNEYS_URL}{attorney_id}/"

    response = None
    for attempt in range(max_retries + 1):
        try:
            response = requests.get(
                url,
                headers={
                    "Authorization": f"Token {token}",
                    "Accept": "application/json",
                },
                timeout=timeout_seconds,
            )
        except (requests.RequestException, TimeoutError) as error:
            if attempt >= max_retries:
                print(
                    "CourtListener attorneys endpoint failed after retries for "
                    f"attorney {attorney_id}: {error}",
                    file=sys.stderr,
                )
                return None

            print(
                "CourtListener attorneys endpoint timed out. "
                f"Waiting {retry_backoff_seconds:g}s before retrying attorney {attorney_id}",
                file=sys.stderr,
            )
            if retry_backoff_seconds > 0:
                sleep(retry_backoff_seconds)
            continue

        if response.status_code != 429:
            break

        if attempt >= max_retries:
            break

        retry_after = response.headers.get("Retry-After")
        try:
            wait_seconds = float(retry_after) if retry_after else retry_backoff_seconds
        except ValueError:
            wait_seconds = retry_backoff_seconds

        if wait_seconds > max_rate_limit_wait_seconds:
            print(
                "CourtListener attorneys endpoint requested a long wait "
                f"({wait_seconds:g}s) for attorney {attorney_id}; skipping attorney.",
                file=sys.stderr,
            )
            raise CourtListenerRateLimitDeferred(
                endpoint="attorneys",
                wait_seconds=wait_seconds,
                identifier=f"attorney {attorney_id}",
            )

        print(
            "Rate limited by CourtListener attorneys endpoint. "
            f"Waiting {wait_seconds:g}s before retrying attorney {attorney_id}",
            file=sys.stderr,
        )
        if wait_seconds > 0:
            sleep(wait_seconds)

    response.raise_for_status()
    payload = response.json()
    return payload if isinstance(payload, dict) else None


def enrich_summary_with_defendants(
    summary: dict[str, Any],
    token: str,
    *,
    max_retries: int = 3,
    retry_backoff_seconds: float = 60,
    max_rate_limit_wait_seconds: float = 300,
) -> dict[str, Any]:
    enriched = dict(summary)
    docket_id = enriched.get("docketId")
    if not isinstance(docket_id, int):
        enriched["defendants"] = []
        enriched["hotelDefendants"] = []
        return enriched

    defendants = fetch_defendants_for_docket(
        docket_id,
        token,
        max_retries=max_retries,
        retry_backoff_seconds=retry_backoff_seconds,
        max_rate_limit_wait_seconds=max_rate_limit_wait_seconds,
    )
    return case_summary_with_real_defendants(enriched, defendants)


def case_summary_with_real_defendants(
    summary: dict[str, Any],
    defendants: Iterable[str],
) -> dict[str, Any]:
    enriched = dict(summary)
    enriched["defendants"] = unique_nonempty(str(defendant) for defendant in defendants)
    enriched["hotelDefendants"] = [
        defendant for defendant in enriched["defendants"] if is_hotel_defendant_name(defendant)
    ]
    enriched["reviewStatus"] = classify_review_status(enriched)
    return enriched


def absolute_courtlistener_url(path_or_url: str | None) -> str | None:
    if not path_or_url:
        return None
    if path_or_url.startswith(("http://", "https://")):
        return path_or_url
    if not path_or_url.startswith("/"):
        path_or_url = f"/{path_or_url}"
    return f"{COURTLISTENER_BASE_URL}{path_or_url}"


def summarize_search_result(result: dict[str, Any]) -> dict[str, Any]:
    parties = result.get("party") or []
    if not isinstance(parties, list):
        parties = []

    return {
        "caseName": result.get("caseName"),
        "dateFiled": result.get("dateFiled"),
        "district": result.get("court"),
        "districtCode": result.get("court_id"),
        "caseNumber": result.get("docketNumber"),
        "docketId": result.get("docket_id"),
        "cause": result.get("cause"),
        "dateFinished": result.get("dateTerminated"),
        "possibleDefendants": extract_possible_defendants(result.get("caseName"), parties),
        "parties": parties,
        "url": absolute_courtlistener_url(result.get("docket_absolute_url")),
    }


def normalized_bulk_match_text(value: str | None) -> str:
    text = (value or "").casefold()
    text = text.replace("§§", " sections ")
    text = text.replace("§", " section ")
    text = text.replace("&sect;", " section ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def prepare_bulk_code_section_references(
    references: Iterable[dict[str, str]],
) -> list[dict[str, str]]:
    prepared: list[dict[str, str]] = []
    for reference in references:
        code_section = reference.get("codeSection") or ""
        normalized_code = normalized_bulk_match_text(code_section)
        if not normalized_code:
            continue
        prepared_reference = dict(reference)
        prepared_reference["bulkNormalizedCodeSection"] = normalized_code
        prepared.append(prepared_reference)
    return prepared


def bulk_code_section_matches(
    row: dict[str, str],
    references: Iterable[dict[str, str]],
) -> list[dict[str, str]]:
    combined_text = normalized_bulk_match_text(
        " ".join(
            [
                row.get("case_name") or "",
                row.get("case_name_full") or "",
                row.get("cause") or "",
                row.get("nature_of_suit") or "",
                row.get("docket_number") or "",
            ]
        )
    )
    matches: list[dict[str, str]] = []
    for reference in references:
        code_section = reference.get("codeSection") or ""
        if not code_section:
            continue
        normalized_code = reference.get("bulkNormalizedCodeSection") or normalized_bulk_match_text(
            code_section
        )
        if normalized_code and normalized_code in combined_text:
            matches.append(reference)
    return matches


def bulk_docket_is_relevant(
    row: dict[str, str],
    *,
    discovery_mode: str = "strict",
    code_section_matches: Iterable[dict[str, str]] = (),
) -> bool:
    combined_text = " ".join(
        [
            row.get("case_name") or "",
            row.get("case_name_full") or "",
            row.get("cause") or "",
            row.get("nature_of_suit") or "",
        ]
    ).casefold()
    has_hotel_signal = any(term in combined_text for term in HOTEL_TERMS)
    has_trafficking_signal_value = has_trafficking_signal(combined_text)
    has_code_section_signal = any(True for _match in code_section_matches)
    if discovery_mode == "strict":
        return has_hotel_signal and has_trafficking_signal_value
    if discovery_mode == "trafficking":
        return has_trafficking_signal_value
    if discovery_mode == "hotel":
        return has_hotel_signal
    if discovery_mode == "broad":
        return has_hotel_signal or has_trafficking_signal_value
    if discovery_mode == "code_sections":
        return has_code_section_signal
    if discovery_mode == "comprehensive":
        return has_trafficking_signal_value or has_code_section_signal
    raise ValueError(f"Unknown bulk discovery mode: {discovery_mode}")


def bulk_docket_summary_from_row(
    row: dict[str, str],
    *,
    code_section_matches: Iterable[dict[str, str]] = (),
) -> dict[str, Any] | None:
    docket_id_text = str(row.get("id") or "").strip()
    if not docket_id_text.isdigit():
        return None

    case_name = clean_party_name(row.get("case_name_full") or row.get("case_name") or "")
    if not case_name:
        return None

    district_code = clean_party_name(row.get("court_id") or "")
    cause = clean_party_name(row.get("cause") or "")
    matches = list(code_section_matches)
    summary = {
        "caseName": case_name,
        "dateFiled": row.get("date_filed") or None,
        "district": district_code or None,
        "districtCode": district_code or None,
        "caseNumber": row.get("docket_number") or None,
        "docketId": int(docket_id_text),
        "cause": cause or None,
        "dateFinished": row.get("date_terminated") or None,
        "possibleDefendants": extract_possible_defendants(case_name, []),
        "parties": [],
        "url": f"{COURTLISTENER_BASE_URL}/docket/{int(docket_id_text)}/",
        "queryUsed": "bulk:dockets",
        "matchedCategory": "BULK_DOCKET_DISCOVERY",
        "source": "courtlistener_bulk_dockets",
    }
    if matches:
        first_match = matches[0]
        summary["matchedCodeSection"] = first_match.get("codeSection")
        summary["matchedCodeSections"] = unique_nonempty(
            match.get("codeSection") or "" for match in matches
        )
        summary["matchedJurisdiction"] = first_match.get("jurisdiction")
        summary["matchedStateAbbrev"] = first_match.get("stateAbbrev")
        summary["matchedCategory"] = first_match.get("normalizedCategory")
        summary["matchedVictimType"] = first_match.get("victimType")
        summary["matchedStatuteTitle"] = first_match.get("statuteTitle")
        summary["queriesUsed"] = ["bulk:dockets", "bulk:code_sections"]
    summary["reviewStatus"] = classify_review_status(summary)
    return summary


@contextmanager
def open_bulk_csv_text(source: str | Path) -> Iterable[io.TextIOBase]:
    source_text = str(source)
    if source_text.startswith(("http://", "https://")):
        response = requests.get(source_text, stream=True, timeout=60)
        response.raise_for_status()
        response.raw.decode_content = True
        if source_text.endswith(".bz2"):
            binary_file = bz2.BZ2File(response.raw)
        else:
            binary_file = response.raw
        text_file = io.TextIOWrapper(binary_file, encoding="utf-8", newline="")
        try:
            yield text_file
        finally:
            text_file.close()
            response.close()
        return

    path = Path(source)
    if path.suffix == ".bz2":
        text_file = bz2.open(path, mode="rt", encoding="utf-8", newline="")
    else:
        text_file = path.open(mode="r", encoding="utf-8", newline="")
    try:
        yield text_file
    finally:
        text_file.close()


def discover_bulk_docket_candidates(
    source: str | Path,
    *,
    limit: int = 1000,
    skip_candidates: int = 0,
    discovery_mode: str = "strict",
    code_section_references: Iterable[dict[str, str]] = (),
    progress_every_rows: int = 250000,
) -> list[dict[str, Any]]:
    if discovery_mode not in BULK_DISCOVERY_MODES:
        raise ValueError(f"Unknown bulk discovery mode: {discovery_mode}")

    summaries: list[dict[str, Any]] = []
    references = prepare_bulk_code_section_references(code_section_references)
    candidates_seen = 0
    with open_bulk_csv_text(source) as csv_file:
        reader = csv.DictReader(csv_file)
        for rows_seen, row in enumerate(reader, start=1):
            if progress_every_rows > 0 and rows_seen % progress_every_rows == 0:
                print(
                    "Bulk docket scan progress: "
                    f"{rows_seen} rows, {candidates_seen} matching candidates seen, "
                    f"{len(summaries)} collected.",
                    file=sys.stderr,
                )
            if len(summaries) >= limit:
                break
            matches = bulk_code_section_matches(row, references) if references else []
            if not bulk_docket_is_relevant(
                row,
                discovery_mode=discovery_mode,
                code_section_matches=matches,
            ):
                continue
            summary = bulk_docket_summary_from_row(row, code_section_matches=matches)
            if summary is not None:
                if candidates_seen < max(skip_candidates, 0):
                    candidates_seen += 1
                    continue
                candidates_seen += 1
                summaries.append(summary)

    return dedupe_case_summaries(summaries)


def search_courtlistener(
    query: str,
    token: str,
    *,
    result_type: str = "r",
    limit: int = 20,
    timeout_seconds: float = 30,
    max_retries: int = 3,
    retry_backoff_seconds: float = 60,
    max_rate_limit_wait_seconds: float = 300,
    search_state_path: str | Path | None = None,
    resume_search_state: bool = False,
    initial_search_state: dict[str, Any] | None = None,
    search_state_callback: Any | None = None,
    page_callback: Any | None = None,
    collect_results: bool = True,
) -> list[dict[str, Any]]:
    token = normalize_api_token(token)
    url: str | None = COURTLISTENER_SEARCH_URL
    params: dict[str, str] | None = {"q": query, "type": result_type}
    summaries: list[dict[str, Any]] = []
    collected_count = 0

    if initial_search_state:
        next_url = initial_search_state.get("nextUrl")
        if next_url:
            url = str(next_url)
            params = None
    elif resume_search_state and search_state_path:
        state = load_search_state(search_state_path)
        next_url = state.get("nextUrl")
        if next_url:
            url = str(next_url)
            params = None

    unlimited = limit <= 0

    while url and (unlimited or collected_count < limit):
        response = None
        for attempt in range(max_retries + 1):
            try:
                response = requests.get(
                    url,
                    params=params,
                    headers={
                        "Authorization": f"Token {token}",
                        "Accept": "application/json",
                    },
                    timeout=timeout_seconds,
                )
            except (requests.RequestException, TimeoutError) as error:
                if attempt >= max_retries:
                    print(
                        "CourtListener search failed after retries for "
                        f"{query}: {error}",
                        file=sys.stderr,
                    )
                    return summaries

                print(
                    "CourtListener search timed out. "
                    f"Waiting {retry_backoff_seconds:g}s before retrying: {query}",
                    file=sys.stderr,
                )
                if retry_backoff_seconds > 0:
                    sleep(retry_backoff_seconds)
                continue

            if response.status_code != 429:
                break

            if attempt >= max_retries:
                break

            retry_after = response.headers.get("Retry-After")
            try:
                wait_seconds = float(retry_after) if retry_after else retry_backoff_seconds
            except ValueError:
                wait_seconds = retry_backoff_seconds

            if wait_seconds > max_rate_limit_wait_seconds:
                print(
                    "CourtListener search requested a long wait "
                    f"({wait_seconds:g}s); stopping this search early.",
                    file=sys.stderr,
                )
                if search_state_path:
                    state = {
                        "query": query,
                        "resultType": result_type,
                        "nextUrl": url,
                        "completed": False,
                        "pausedByRateLimitSeconds": wait_seconds,
                        "resultsCollectedInRun": collected_count,
                    }
                    write_search_state(search_state_path, state)
                    if search_state_callback:
                        search_state_callback(state)
                elif search_state_callback:
                    search_state_callback(
                        {
                            "query": query,
                            "resultType": result_type,
                            "nextUrl": url,
                            "completed": False,
                            "pausedByRateLimitSeconds": wait_seconds,
                            "resultsCollectedInRun": collected_count,
                        }
                    )
                return summaries

            print(
                f"Rate limited by CourtListener. Waiting {wait_seconds:g}s before retrying: {query}",
                file=sys.stderr,
            )
            if wait_seconds > 0:
                sleep(wait_seconds)

        response.raise_for_status()

        payload = response.json()
        results = payload.get("results") or []
        page_summaries: list[dict[str, Any]] = []
        for result in results:
            if not unlimited and collected_count >= limit:
                break
            summary = summarize_search_result(result)
            summary["queryUsed"] = query
            if collect_results:
                summaries.append(summary)
            page_summaries.append(summary)
            collected_count += 1

        url = payload.get("next")
        params = None
        if page_summaries and page_callback:
            page_callback(page_summaries)
        state = {
            "query": query,
            "resultType": result_type,
            "nextUrl": url,
            "completed": url is None,
            "pausedByRateLimitSeconds": None,
            "resultsCollectedInRun": collected_count,
        }
        if search_state_path:
            write_search_state(search_state_path, state)
        if search_state_callback:
            search_state_callback(state)

    return summaries


def search_code_section_queries(
    query_specs: Iterable[dict[str, str]],
    token: str,
    *,
    result_type: str = "r",
    limit_per_query: int = 10,
    max_queries: int | None = None,
    delay_seconds: float = 0,
    max_retries: int = 3,
    retry_backoff_seconds: float = 60,
    include_parties: bool = False,
    max_rate_limit_wait_seconds: float = 300,
) -> list[dict[str, Any]]:
    summaries: list[dict[str, Any]] = []

    for index, query_spec in enumerate(query_specs):
        if max_queries is not None and index >= max_queries:
            break

        query_summaries = search_courtlistener(
            query_spec["query"],
            token,
            result_type=result_type,
            limit=limit_per_query,
            max_retries=max_retries,
            retry_backoff_seconds=retry_backoff_seconds,
            max_rate_limit_wait_seconds=max_rate_limit_wait_seconds,
        )
        for summary in query_summaries:
            enriched = dict(summary)
            enriched["matchedCodeSection"] = query_spec["codeSection"]
            enriched["matchedJurisdiction"] = query_spec["jurisdiction"]
            enriched["matchedStateAbbrev"] = query_spec["stateAbbrev"]
            enriched["matchedCategory"] = query_spec["normalizedCategory"]
            enriched["matchedVictimType"] = query_spec["victimType"]
            enriched["matchedStatuteTitle"] = query_spec["statuteTitle"]
            enriched["queryUsed"] = query_spec["query"]
            if include_parties:
                enriched = enrich_summary_with_defendants(
                    enriched,
                    token,
                    max_retries=max_retries,
                    retry_backoff_seconds=retry_backoff_seconds,
                    max_rate_limit_wait_seconds=max_rate_limit_wait_seconds,
                )
                if delay_seconds > 0:
                    sleep(delay_seconds)
            enriched["reviewStatus"] = classify_review_status(enriched)
            summaries.append(enriched)

        if delay_seconds > 0:
            sleep(delay_seconds)

    return dedupe_case_summaries(summaries)


def write_json_output(results: list[dict[str, Any]], output_path: str | Path) -> None:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(results, indent=2, ensure_ascii=False) + "\n")


def load_json_results(input_path: str | Path) -> list[dict[str, Any]]:
    payload = json.loads(Path(input_path).read_text())
    if not isinstance(payload, list):
        raise ValueError("CourtListener JSON payload must be a list of case summaries")
    return [item for item in payload if isinstance(item, dict)]


def write_search_state(path: str | Path, state: dict[str, Any]) -> None:
    state_path = Path(path)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n")


def load_search_state(path: str | Path) -> dict[str, Any]:
    state_path = Path(path)
    if not state_path.exists():
        return {}
    payload = json.loads(state_path.read_text())
    if not isinstance(payload, dict):
        raise ValueError("CourtListener search state must be a JSON object")
    return payload


def hotel_case_db_record(summary: dict[str, Any]) -> dict[str, Any]:
    docket_id = summary.get("docketId")
    if not isinstance(docket_id, int):
        raise ValueError("CourtListener summary is missing integer docketId")

    return {
        "courtlistener_docket_id": docket_id,
        "case_name": summary.get("caseName") or "",
        "date_filed": summary.get("dateFiled") or None,
        "date_finished": summary.get("dateFinished") or None,
        "district": summary.get("district") or None,
        "district_code": summary.get("districtCode") or None,
        "case_number": summary.get("caseNumber") or None,
        "cause": summary.get("cause") or None,
        "courtlistener_url": summary.get("url") or None,
        "party_case_type": summary.get("partyCaseType")
        or classify_party_case_type(
            summary.get("caseName"),
            summary.get("defendants") or summary.get("possibleDefendants"),
        ),
        "review_status": summary.get("reviewStatus") or classify_review_status(summary),
        "related_districts_text": summary.get("relatedDistrictsText") or None,
        "plaintiffs": summary.get("plaintiffs") or None,
        "plaintiffs_by_district": summary.get("plaintiffsByDistrict") or None,
        "source_payload": summary,
    }


def hotel_case_defendant_records(summary: dict[str, Any]) -> list[dict[str, Any]]:
    real_defendants = summary.get("defendants") or []
    possible_defendants = summary.get("possibleDefendants") or []
    defendant_names = real_defendants or possible_defendants
    source = "courtlistener_parties" if real_defendants else "search_result"
    hotel_defendants = {
        defendant.casefold()
        for defendant in summary.get("hotelDefendants") or []
    }

    records = []
    for name in unique_nonempty(str(defendant) for defendant in defendant_names):
        records.append(
            {
                "name": name,
                "is_hotel_defendant": name.casefold() in hotel_defendants
                or is_hotel_defendant_name(name),
                "source": source,
            }
        )
    return records


def should_replace_existing_defendants(
    summary: dict[str, Any],
    *,
    has_existing_party_defendants: bool,
) -> bool:
    if summary.get("defendants"):
        return True

    return not has_existing_party_defendants


def hotel_case_match_records(summary: dict[str, Any]) -> list[dict[str, Any]]:
    code_sections = summary.get("matchedCodeSections") or [summary.get("matchedCodeSection")]
    queries = summary.get("queriesUsed") or [summary.get("queryUsed")]
    normalized_code_sections = unique_nonempty(str(value or "") for value in code_sections)
    if not normalized_code_sections:
        normalized_code_sections = [None]

    records: list[dict[str, Any]] = []
    for code_section in normalized_code_sections:
        for query in unique_nonempty(str(value or "") for value in queries):
            records.append(
                {
                    "matched_code_section": code_section,
                    "matched_category": summary.get("matchedCategory") or None,
                    "matched_jurisdiction": summary.get("matchedJurisdiction") or None,
                    "matched_state_abbrev": summary.get("matchedStateAbbrev") or None,
                    "matched_victim_type": summary.get("matchedVictimType") or None,
                    "matched_statute_title": summary.get("matchedStatuteTitle") or None,
                    "query_used": query,
                }
            )
    return records


def import_results_to_db(results: list[dict[str, Any]], database_url: str) -> dict[str, int]:
    import psycopg
    from psycopg.types.json import Jsonb

    counts = {"cases": 0, "defendants": 0, "matches": 0, "skipped": 0}

    with psycopg.connect(database_url) as connection:
        with connection.cursor() as cursor:
            for summary in results:
                try:
                    case_record = hotel_case_db_record(summary)
                except ValueError:
                    counts["skipped"] += 1
                    continue

                cursor.execute(
                    """
                    insert into api.hotel_trafficking_cases (
                        courtlistener_docket_id,
                        case_name,
                        date_filed,
                        date_finished,
                        district,
                        district_code,
                        case_number,
                        cause,
                        courtlistener_url,
                        party_case_type,
                        review_status,
                        related_districts_text,
                        plaintiffs,
                        plaintiffs_by_district,
                        source_payload,
                        last_seen_at
                    )
                    values (
                        %(courtlistener_docket_id)s,
                        %(case_name)s,
                        %(date_filed)s,
                        %(date_finished)s,
                        %(district)s,
                        %(district_code)s,
                        %(case_number)s,
                        %(cause)s,
                        %(courtlistener_url)s,
                        %(party_case_type)s,
                        %(review_status)s,
                        %(related_districts_text)s,
                        %(plaintiffs)s,
                        %(plaintiffs_by_district)s,
                        %(source_payload)s,
                        now()
                    )
                    on conflict (courtlistener_docket_id) do update set
                        case_name = excluded.case_name,
                        date_filed = excluded.date_filed,
                        date_finished = excluded.date_finished,
                        district = excluded.district,
                        district_code = excluded.district_code,
                        case_number = excluded.case_number,
                        cause = excluded.cause,
                        courtlistener_url = excluded.courtlistener_url,
                        party_case_type = excluded.party_case_type,
                        review_status = excluded.review_status,
                        related_districts_text = excluded.related_districts_text,
                        plaintiffs = excluded.plaintiffs,
                        plaintiffs_by_district = excluded.plaintiffs_by_district,
                        source_payload = excluded.source_payload,
                        last_seen_at = now()
                    returning id
                    """,
                    {
                        **case_record,
                        "plaintiffs_by_district": Jsonb(
                            case_record["plaintiffs_by_district"] or []
                        ),
                        "source_payload": Jsonb(case_record["source_payload"]),
                    },
                )
                case_id = cursor.fetchone()[0]
                counts["cases"] += 1

                cursor.execute(
                    """
                    select exists (
                        select 1
                        from api.hotel_trafficking_defendants
                        where case_id = %s
                          and source = 'courtlistener_parties'
                    )
                    """,
                    (case_id,),
                )
                has_existing_party_defendants = cursor.fetchone()[0]
                if should_replace_existing_defendants(
                    summary,
                    has_existing_party_defendants=has_existing_party_defendants,
                ):
                    cursor.execute(
                        "delete from api.hotel_trafficking_defendants where case_id = %s",
                        (case_id,),
                    )
                    for defendant_record in hotel_case_defendant_records(summary):
                        cursor.execute(
                            """
                            insert into api.hotel_trafficking_defendants (
                                case_id,
                                name,
                                is_hotel_defendant,
                                source
                            )
                            values (%s, %s, %s, %s)
                            on conflict do nothing
                            """,
                            (
                                case_id,
                                defendant_record["name"],
                                defendant_record["is_hotel_defendant"],
                                defendant_record["source"],
                            ),
                        )
                        counts["defendants"] += 1

                cursor.execute(
                    "delete from api.hotel_trafficking_case_matches where case_id = %s",
                    (case_id,),
                )
                for match_record in hotel_case_match_records(summary):
                    cursor.execute(
                        """
                        insert into api.hotel_trafficking_case_matches (
                            case_id,
                            matched_code_section,
                            matched_category,
                            matched_jurisdiction,
                            matched_state_abbrev,
                            matched_victim_type,
                            matched_statute_title,
                            query_used
                        )
                        values (%s, %s, %s, %s, %s, %s, %s, %s)
                        on conflict do nothing
                        """,
                        (
                            case_id,
                            match_record["matched_code_section"],
                            match_record["matched_category"],
                            match_record["matched_jurisdiction"],
                            match_record["matched_state_abbrev"],
                            match_record["matched_victim_type"],
                            match_record["matched_statute_title"],
                            match_record["query_used"],
                        ),
                    )
                    counts["matches"] += 1

    return counts


def seed_courtlistener_search_jobs_in_db(
    database_url: str,
    queries: Iterable[str],
    *,
    result_type: str = "r",
) -> dict[str, int]:
    import psycopg

    counts = {"queries": 0, "jobs_inserted": 0, "jobs_existing": 0}
    with psycopg.connect(database_url) as connection:
        with connection.cursor() as cursor:
            for query in queries:
                clean_query = query.strip()
                if not clean_query:
                    continue
                counts["queries"] += 1
                cursor.execute(
                    """
                    insert into api.courtlistener_search_jobs (
                        query,
                        result_type,
                        status,
                        run_after
                    )
                    values (%s, %s, 'pending', now())
                    on conflict (query, result_type) do update set
                        status = case
                            when api.courtlistener_search_jobs.completed then 'done'
                            else api.courtlistener_search_jobs.status
                        end,
                        run_after = case
                            when api.courtlistener_search_jobs.completed
                                then api.courtlistener_search_jobs.run_after
                            else least(api.courtlistener_search_jobs.run_after, now())
                        end,
                        updated_at = now()
                    returning (xmax = 0) as inserted
                    """,
                    (clean_query, result_type),
                )
                inserted = cursor.fetchone()[0]
                if inserted:
                    counts["jobs_inserted"] += 1
                else:
                    counts["jobs_existing"] += 1
    return counts


def update_courtlistener_search_job_state(
    database_url: str,
    job_id: int,
    state: dict[str, Any],
    *,
    batch_label: str,
) -> None:
    import psycopg

    completed = bool(state.get("completed"))
    wait_seconds = state.get("pausedByRateLimitSeconds")
    status = "done" if completed else "paused"
    run_after_sql = "now()"
    if wait_seconds:
        run_after_sql = "now() + (%s * interval '1 second')"

    params: list[Any] = [
        state.get("nextUrl"),
        completed,
        status,
        batch_label,
        int(state.get("resultsCollectedInRun") or 0),
        wait_seconds,
    ]
    if wait_seconds:
        params.append(wait_seconds)
    params.append(job_id)

    with psycopg.connect(database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                update api.courtlistener_search_jobs
                set
                    next_url = %s,
                    completed = %s,
                    status = %s,
                    last_batch_label = %s,
                    last_results_count = %s,
                    last_wait_seconds = %s,
                    run_after = {run_after_sql},
                    completed_at = case when %s then now() else completed_at end,
                    locked_at = null,
                    locked_by = null,
                    last_error = null,
                    updated_at = now()
                where id = %s
                """,
                [*params[:-1], completed, params[-1]],
            )


def run_courtlistener_search_queue_in_db(
    database_url: str,
    token: str,
    *,
    job_limit: int = 1,
    result_limit: int = 0,
    worker_id: str = "local-search",
    max_retries: int = 8,
    retry_backoff_seconds: float = 180,
    max_rate_limit_wait_seconds: float = 600,
) -> dict[str, Any]:
    import psycopg
    from psycopg.rows import dict_row

    counts: dict[str, Any] = {
        "jobs_claimed": 0,
        "jobs_done": 0,
        "jobs_paused": 0,
        "jobs_failed": 0,
        "cases": 0,
        "defendants": 0,
        "matches": 0,
        "skipped": 0,
        "details": [],
    }

    with psycopg.connect(database_url, row_factory=dict_row) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                select id, query, result_type, next_url, completed
                from api.courtlistener_search_jobs
                where completed = false
                  and (
                    (status in ('pending', 'paused', 'failed') and run_after <= now())
                    or (status = 'running' and locked_at < now() - interval '30 minutes')
                  )
                order by run_after, id
                limit %s
                for update skip locked
                """,
                (job_limit,),
            )
            jobs = cursor.fetchall()
            counts["jobs_claimed"] = len(jobs)
            for job in jobs:
                cursor.execute(
                    """
                    update api.courtlistener_search_jobs
                    set
                        status = 'running',
                        locked_at = now(),
                        locked_by = %s,
                        updated_at = now()
                    where id = %s
                    """,
                    (worker_id, job["id"]),
                )

    for job in jobs:
        job_id = job["id"]
        batch_label = f"job_{job_id}"
        last_state: dict[str, Any] = {
            "nextUrl": job["next_url"],
            "completed": job["completed"],
        }

        def state_callback(state: dict[str, Any]) -> None:
            nonlocal last_state
            last_state = dict(state)
            update_courtlistener_search_job_state(
                database_url,
                job_id,
                last_state,
                batch_label=batch_label,
            )

        def page_callback(page_summaries: list[dict[str, Any]]) -> None:
            import_counts = import_results_to_db(page_summaries, database_url)
            for key in ("cases", "defendants", "matches", "skipped"):
                counts[key] += import_counts[key]
            with psycopg.connect(database_url) as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        """
                        update api.courtlistener_search_jobs
                        set
                            total_results_imported = total_results_imported + %s,
                            last_imported_at = now(),
                            updated_at = now()
                        where id = %s
                        """,
                        (import_counts["cases"], job_id),
                    )

        try:
            summaries = search_courtlistener(
                job["query"],
                token,
                result_type=job["result_type"],
                limit=result_limit,
                max_retries=max_retries,
                retry_backoff_seconds=retry_backoff_seconds,
                max_rate_limit_wait_seconds=max_rate_limit_wait_seconds,
                initial_search_state=last_state,
                search_state_callback=state_callback,
                page_callback=page_callback,
                collect_results=False,
            )
            completed = bool(last_state.get("completed"))
            if completed:
                counts["jobs_done"] += 1
            else:
                counts["jobs_paused"] += 1
            counts["details"].append(
                {
                    "job_id": job_id,
                    "query": job["query"],
                    "completed": completed,
                    "results": int(last_state.get("resultsCollectedInRun") or 0),
                }
            )
        except Exception as error:
            with psycopg.connect(database_url) as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        """
                        update api.courtlistener_search_jobs
                        set
                            status = 'failed',
                            attempts = attempts + 1,
                            last_error = %s,
                            locked_at = null,
                            locked_by = null,
                            updated_at = now()
                        where id = %s
                        """,
                        (str(error), job_id),
                    )
            counts["jobs_failed"] += 1
    return counts


def normalize_existing_defendants_in_db(database_url: str) -> dict[str, int]:
    import psycopg

    counts = {"source_defendants": 0, "groups": 0, "aliases": 0, "skipped": 0}

    with psycopg.connect(database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                select min(name) as name
                from api.hotel_trafficking_defendants
                where nullif(trim(name), '') is not null
                group by lower(name)
                order by name
                """
            )
            names = [row[0] for row in cursor.fetchall()]
            counts["source_defendants"] = len(names)

            for name in names:
                record = defendant_normalization_record(name)
                if not record["normalized_name"]:
                    counts["skipped"] += 1
                    continue

                cursor.execute(
                    """
                    insert into api.hotel_trafficking_defendant_groups (
                        canonical_name,
                        review_status,
                        updated_at
                    )
                    values (%s, 'suggested', now())
                    on conflict (canonical_name) do update set
                        updated_at = now()
                    returning id
                    """,
                    (record["suggested_canonical_name"],),
                )
                group_id = cursor.fetchone()[0]

                cursor.execute(
                    """
                    insert into api.hotel_trafficking_defendant_aliases (
                        group_id,
                        original_name,
                        normalized_name,
                        suggested_canonical_name,
                        confidence,
                        review_status,
                        match_reason,
                        updated_at
                    )
                    values (%s, %s, %s, %s, %s, %s, %s, now())
                    on conflict (lower(original_name)) do update set
                        group_id = excluded.group_id,
                        normalized_name = excluded.normalized_name,
                        suggested_canonical_name = excluded.suggested_canonical_name,
                        confidence = excluded.confidence,
                        review_status = excluded.review_status,
                        match_reason = excluded.match_reason,
                        updated_at = now()
                    """,
                    (
                        group_id,
                        record["original_name"],
                        record["normalized_name"],
                        record["suggested_canonical_name"],
                        record["confidence"],
                        record["review_status"],
                        record["match_reason"],
                    ),
                )

            cursor.execute("select count(*) from api.hotel_trafficking_defendant_groups")
            counts["groups"] = cursor.fetchone()[0]
            cursor.execute("select count(*) from api.hotel_trafficking_defendant_aliases")
            counts["aliases"] = cursor.fetchone()[0]

    return counts


def classify_existing_party_case_types_in_db(database_url: str) -> dict[str, int]:
    import psycopg
    from psycopg.rows import dict_row

    counts = {
        "cases": 0,
        "person_vs_entity": 0,
        "person_vs_person": 0,
        "entity_vs_entity": 0,
        "entity_vs_person": 0,
    }

    with psycopg.connect(database_url, row_factory=dict_row) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                select
                    c.id,
                    c.case_name,
                    array_remove(array_agg(d.name order by d.name), null) as defendants
                from api.hotel_trafficking_cases c
                left join api.hotel_trafficking_defendants d
                    on d.case_id = c.id
                group by c.id, c.case_name
                order by c.id
                """
            )
            rows = cursor.fetchall()
            counts["cases"] = len(rows)

            for row in rows:
                party_case_type = classify_party_case_type(
                    row["case_name"],
                    row["defendants"] or [],
                )
                cursor.execute(
                    """
                    update api.hotel_trafficking_cases
                    set
                        party_case_type = %s,
                        updated_at = now()
                    where id = %s
                    """,
                    (party_case_type, row["id"]),
                )
                counts[party_case_type] += 1

    return counts


def update_existing_party_case_type_for_case(
    cursor: Any,
    *,
    case_id: int,
    case_name: str,
) -> str:
    cursor.execute(
        """
        select name
        from api.hotel_trafficking_defendants
        where case_id = %s
        order by name
        """,
        (case_id,),
    )
    defendants = [
        row["name"] if isinstance(row, dict) else row[0]
        for row in cursor.fetchall()
    ]
    party_case_type = classify_party_case_type(case_name, defendants)
    cursor.execute(
        """
        update api.hotel_trafficking_cases
        set
            party_case_type = %s,
            source_payload = jsonb_set(
                source_payload,
                '{courtlistenerPartyCaseTypeClassifiedAt}',
                to_jsonb(now()::text),
                true
            ),
            updated_at = now()
        where id = %s
        """,
        (party_case_type, case_id),
    )
    return party_case_type


def enrich_existing_case_bundle_in_db(
    database_url: str,
    token: str,
    *,
    review_status: str = "likely_relevant",
    case_id: int | None = None,
    limit: int = 5,
    delay_seconds: float = 0,
    max_retries: int = 3,
    retry_backoff_seconds: float = 60,
    max_rate_limit_wait_seconds: float = 300,
) -> dict[str, int]:
    import psycopg
    from psycopg.rows import dict_row

    counts = {
        "candidates": 0,
        "cases_processed": 0,
        "defendants": 0,
        "attorneys": 0,
        "documents": 0,
        "free_pdfs": 0,
        "purchase_required": 0,
        "related_districts": 0,
        "no_defendants": 0,
        "no_attorney_links": 0,
        "no_documents": 0,
        "no_related_districts": 0,
        "skipped": 0,
    }

    with psycopg.connect(database_url, row_factory=dict_row) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                select
                    c.id,
                    c.case_name,
                    c.case_number,
                    c.district_code,
                    c.source_payload,
                    c.related_districts_text,
                    c.plaintiffs,
                    c.plaintiffs_by_district,
                    exists (
                        select 1
                        from api.hotel_trafficking_defendants d
                        where d.case_id = c.id
                          and d.source = 'courtlistener_parties'
                    ) as has_party_defendants,
                    exists (
                        select 1
                        from api.hotel_trafficking_defendant_attorneys a
                        where a.case_id = c.id
                    ) as has_attorneys,
                    exists (
                        select 1
                        from api.hotel_trafficking_case_documents doc
                        where doc.case_id = c.id
                    ) as has_documents
                from api.hotel_trafficking_cases c
                where c.review_status = %s
                  and (%s::bigint is null or c.id = %s)
                  and (
                    (
                        not (c.source_payload ? 'courtlistenerPartiesNoDefendantsAt')
                        and not exists (
                            select 1
                            from api.hotel_trafficking_defendants d
                            where d.case_id = c.id
                              and d.source = 'courtlistener_parties'
                        )
                    )
                    or (
                        not (c.source_payload ? 'courtlistenerDefendantAttorneysNoDetailsAt')
                        and exists (
                            select 1
                            from api.hotel_trafficking_defendants d
                            where d.case_id = c.id
                              and d.source = 'courtlistener_parties'
                        )
                        and not exists (
                            select 1
                            from api.hotel_trafficking_defendant_attorneys a
                            where a.case_id = c.id
                        )
                    )
                    or (
                        not (c.source_payload ? 'courtlistenerCaseDocumentsNoDetailsAt')
                        and not exists (
                            select 1
                            from api.hotel_trafficking_case_documents doc
                            where doc.case_id = c.id
                        )
                    )
                    or (
                        (
                            c.related_districts_text is null
                            or c.plaintiffs is null
                            or c.plaintiffs_by_district is null
                        )
                        and not (c.source_payload ? 'courtlistenerRelatedFilingNoDetailsAt')
                        and (
                            c.district_code = 'jpml'
                            or c.case_name ilike '%%MDL%%'
                            or c.case_name ilike 'IN RE:%%'
                            or c.case_number ilike '%%MDL%%'
                            or c.source_payload::text ilike '%%transfer%%'
                        )
                        and (
                            c.case_name ilike '%%hotel%%'
                            or c.case_name ilike '%%motel%%'
                            or c.case_name ilike '%%inn%%'
                            or c.case_name ilike '%%wyndham%%'
                            or c.case_name ilike '%%red roof%%'
                            or c.case_name ilike '%%g6 hospitality%%'
                            or c.case_name ilike '%%choice hotels%%'
                        )
                    )
                  )
                order by c.date_filed desc nulls last, c.id
                limit %s
                """,
                (review_status, case_id, case_id, limit),
            )
            rows = cursor.fetchall()
            counts["candidates"] = len(rows)

    for row in rows:
        current_case_id = row["id"]
        if not isinstance(current_case_id, int):
            counts["skipped"] += 1
            continue

        defendants_counts = enrich_existing_case_defendants_in_db(
            database_url,
            token,
            review_status=review_status,
            case_id=current_case_id,
            limit=1,
            delay_seconds=0,
            max_retries=max_retries,
            retry_backoff_seconds=retry_backoff_seconds,
            max_rate_limit_wait_seconds=max_rate_limit_wait_seconds,
        )
        counts["defendants"] += defendants_counts["defendants"]
        counts["no_defendants"] += defendants_counts["no_defendants"]
        counts["skipped"] += defendants_counts["skipped"]

        attorney_counts = enrich_existing_defendant_attorneys_in_db(
            database_url,
            token,
            review_status=review_status,
            case_id=current_case_id,
            limit=1,
            delay_seconds=0,
            max_retries=max_retries,
            retry_backoff_seconds=retry_backoff_seconds,
            max_rate_limit_wait_seconds=max_rate_limit_wait_seconds,
        )
        counts["attorneys"] += attorney_counts["attorneys"]
        counts["no_attorney_links"] += attorney_counts["no_attorney_links"]
        counts["skipped"] += attorney_counts["skipped"]

        document_counts = enrich_existing_case_documents_in_db(
            database_url,
            token,
            review_status=review_status,
            case_id=current_case_id,
            limit=1,
            delay_seconds=0,
            max_retries=max_retries,
            retry_backoff_seconds=retry_backoff_seconds,
            max_rate_limit_wait_seconds=max_rate_limit_wait_seconds,
        )
        counts["documents"] += document_counts["documents"]
        counts["free_pdfs"] += document_counts["free_pdfs"]
        counts["purchase_required"] += document_counts["purchase_required"]
        counts["no_documents"] += document_counts["no_documents"]
        counts["skipped"] += document_counts["skipped"]

        if case_looks_like_related_district_candidate(dict(row)):
            related_counts = enrich_existing_case_related_districts_in_db(
                database_url,
                token,
                case_id=current_case_id,
                limit=1,
                delay_seconds=0,
                max_retries=max_retries,
                retry_backoff_seconds=retry_backoff_seconds,
                max_rate_limit_wait_seconds=max_rate_limit_wait_seconds,
            )
            counts["related_districts"] += related_counts["enriched_cases"]
            counts["no_related_districts"] += related_counts["no_related_districts"]
            counts["skipped"] += related_counts["skipped"]

        with psycopg.connect(database_url) as connection:
            with connection.cursor() as cursor:
                update_existing_party_case_type_for_case(
                    cursor,
                    case_id=current_case_id,
                    case_name=row["case_name"],
                )

        counts["cases_processed"] += 1
        if delay_seconds > 0:
            sleep(delay_seconds)

    return counts


def enrich_existing_case_defendants_in_db(
    database_url: str,
    token: str,
    *,
    review_status: str = "likely_relevant",
    case_id: int | None = None,
    limit: int = 25,
    delay_seconds: float = 0,
    max_retries: int = 3,
    retry_backoff_seconds: float = 60,
    max_rate_limit_wait_seconds: float = 300,
) -> dict[str, int]:
    import psycopg
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb

    counts = {
        "candidates": 0,
        "enriched_cases": 0,
        "defendants": 0,
        "no_defendants": 0,
        "skipped": 0,
    }

    with psycopg.connect(database_url, row_factory=dict_row) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                select
                    c.id,
                    c.courtlistener_docket_id,
                    c.source_payload
                from api.hotel_trafficking_cases c
                where c.review_status = %s
                  and (%s::bigint is null or c.id = %s)
                  and not (c.source_payload ? 'courtlistenerPartiesNoDefendantsAt')
                  and not exists (
                    select 1
                    from api.hotel_trafficking_defendants d
                    where d.case_id = c.id
                      and d.source = 'courtlistener_parties'
                  )
                order by c.date_filed desc nulls last, c.id
                limit %s
                """,
                (review_status, case_id, case_id, limit),
            )
            rows = cursor.fetchall()
            counts["candidates"] = len(rows)

            for row in rows:
                docket_id = row["courtlistener_docket_id"]
                if not isinstance(docket_id, int):
                    counts["skipped"] += 1
                    continue

                summary = dict(row["source_payload"] or {})
                summary["docketId"] = docket_id
                defendants = fetch_defendants_for_docket(
                    docket_id,
                    token,
                    max_retries=max_retries,
                    retry_backoff_seconds=retry_backoff_seconds,
                    max_rate_limit_wait_seconds=max_rate_limit_wait_seconds,
                )
                if not defendants:
                    summary["courtlistenerPartiesNoDefendantsAt"] = "attempted"
                    counts["no_defendants"] += 1
                    cursor.execute(
                        """
                        update api.hotel_trafficking_cases
                        set
                            source_payload = %s,
                            last_seen_at = now(),
                            updated_at = now()
                        where id = %s
                        """,
                        (Jsonb(summary), row["id"]),
                    )
                    if delay_seconds > 0:
                        sleep(delay_seconds)
                    continue

                enriched = case_summary_with_real_defendants(summary, defendants)
                cursor.execute(
                    """
                    update api.hotel_trafficking_cases
                    set
                        source_payload = %s,
                        review_status = %s,
                        last_seen_at = now(),
                        updated_at = now()
                    where id = %s
                    """,
                    (Jsonb(enriched), enriched["reviewStatus"], row["id"]),
                )
                cursor.execute(
                    "delete from api.hotel_trafficking_defendants where case_id = %s",
                    (row["id"],),
                )
                for defendant_record in hotel_case_defendant_records(enriched):
                    cursor.execute(
                        """
                        insert into api.hotel_trafficking_defendants (
                            case_id,
                            name,
                            is_hotel_defendant,
                            source
                        )
                        values (%s, %s, %s, %s)
                        on conflict do nothing
                        """,
                        (
                            row["id"],
                            defendant_record["name"],
                            defendant_record["is_hotel_defendant"],
                            defendant_record["source"],
                        ),
                    )
                    counts["defendants"] += 1

                counts["enriched_cases"] += 1
                if delay_seconds > 0:
                    sleep(delay_seconds)

    return counts


def enrich_existing_defendant_attorneys_in_db(
    database_url: str,
    token: str,
    *,
    review_status: str = "likely_relevant",
    case_id: int | None = None,
    limit: int = 10,
    delay_seconds: float = 0,
    max_retries: int = 3,
    retry_backoff_seconds: float = 60,
    max_rate_limit_wait_seconds: float = 300,
) -> dict[str, int]:
    import psycopg
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb

    counts = {
        "candidates": 0,
        "cases_with_attorney_links": 0,
        "attorneys": 0,
        "missing_defendants": 0,
        "missing_attorney_details": 0,
        "no_attorney_links": 0,
        "skipped": 0,
    }
    attorney_cache: dict[int, dict[str, Any] | None] = {}

    with psycopg.connect(database_url, row_factory=dict_row) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                select
                    c.id,
                    c.courtlistener_docket_id,
                    c.source_payload
                from api.hotel_trafficking_cases c
                where c.review_status = %s
                  and (%s::bigint is null or c.id = %s)
                  and not (c.source_payload ? 'courtlistenerDefendantAttorneysNoDetailsAt')
                  and exists (
                    select 1
                    from api.hotel_trafficking_defendants d
                    where d.case_id = c.id
                      and d.source = 'courtlistener_parties'
                  )
                  and not exists (
                    select 1
                    from api.hotel_trafficking_defendant_attorneys a
                    where a.case_id = c.id
                  )
                order by c.date_filed desc nulls last, c.id
                limit %s
                """,
                (review_status, case_id, case_id, limit),
            )
            rows = cursor.fetchall()
            counts["candidates"] = len(rows)

            for row in rows:
                docket_id = row["courtlistener_docket_id"]
                if not isinstance(docket_id, int):
                    counts["skipped"] += 1
                    continue

                parties = fetch_parties_for_docket(
                    docket_id,
                    token,
                    max_retries=max_retries,
                    retry_backoff_seconds=retry_backoff_seconds,
                    max_rate_limit_wait_seconds=max_rate_limit_wait_seconds,
                )
                attorney_links = extract_defendant_attorney_links(parties, docket_id=docket_id)
                if not attorney_links:
                    source_payload = dict(row["source_payload"] or {})
                    source_payload["courtlistenerDefendantAttorneysNoDetailsAt"] = "attempted"
                    cursor.execute(
                        """
                        update api.hotel_trafficking_cases
                        set
                            source_payload = %s,
                            last_seen_at = now(),
                            updated_at = now()
                        where id = %s
                        """,
                        (Jsonb(source_payload), row["id"]),
                    )
                    counts["no_attorney_links"] += 1
                    if delay_seconds > 0:
                        sleep(delay_seconds)
                    continue

                cursor.execute(
                    """
                    select id, name
                    from api.hotel_trafficking_defendants
                    where case_id = %s
                      and source = 'courtlistener_parties'
                    """,
                    (row["id"],),
                )
                defendants_by_name = {
                    clean_party_name(defendant["name"]).casefold(): defendant["id"]
                    for defendant in cursor.fetchall()
                }

                saved_for_case = 0
                for link in attorney_links:
                    defendant_id = defendants_by_name.get(
                        clean_party_name(link["defendant_name"]).casefold()
                    )
                    if not defendant_id:
                        counts["missing_defendants"] += 1
                        continue

                    attorney_id = link["courtlistener_attorney_id"]
                    attorney_detail = attorney_cache.get(attorney_id)
                    if attorney_id not in attorney_cache:
                        attorney_detail = fetch_attorney_for_id(
                            attorney_id,
                            token,
                            max_retries=max_retries,
                            retry_backoff_seconds=retry_backoff_seconds,
                            max_rate_limit_wait_seconds=max_rate_limit_wait_seconds,
                        )
                        attorney_cache[attorney_id] = attorney_detail

                    if not attorney_detail:
                        counts["missing_attorney_details"] += 1
                        continue

                    attorney_name = clean_party_name(str(attorney_detail.get("name") or ""))
                    if not attorney_name:
                        counts["missing_attorney_details"] += 1
                        continue

                    cursor.execute(
                        """
                        insert into api.hotel_trafficking_defendant_attorneys (
                            case_id,
                            defendant_id,
                            courtlistener_party_id,
                            courtlistener_attorney_id,
                            attorney_name,
                            representation_roles,
                            phone,
                            fax,
                            email,
                            contact_raw,
                            source_payload
                        )
                        values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        on conflict (defendant_id, courtlistener_attorney_id) do update set
                            courtlistener_party_id = excluded.courtlistener_party_id,
                            attorney_name = excluded.attorney_name,
                            representation_roles = excluded.representation_roles,
                            phone = excluded.phone,
                            fax = excluded.fax,
                            email = excluded.email,
                            contact_raw = excluded.contact_raw,
                            source_payload = excluded.source_payload,
                            updated_at = now()
                        """,
                        (
                            row["id"],
                            defendant_id,
                            link["courtlistener_party_id"],
                            attorney_id,
                            attorney_name,
                            Jsonb(link["representation_roles"]),
                            attorney_detail.get("phone") or None,
                            attorney_detail.get("fax") or None,
                            attorney_detail.get("email") or None,
                            attorney_detail.get("contact_raw") or None,
                            Jsonb(attorney_detail),
                        ),
                    )
                    counts["attorneys"] += 1
                    saved_for_case += 1

                if saved_for_case:
                    counts["cases_with_attorney_links"] += 1

                if delay_seconds > 0:
                    sleep(delay_seconds)

    return counts


def enrich_existing_case_documents_in_db(
    database_url: str,
    token: str,
    *,
    review_status: str = "likely_relevant",
    case_id: int | None = None,
    limit: int = 5,
    delay_seconds: float = 0,
    max_retries: int = 3,
    retry_backoff_seconds: float = 60,
    max_rate_limit_wait_seconds: float = 300,
) -> dict[str, int]:
    import psycopg
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb

    counts = {
        "candidates": 0,
        "cases_with_documents": 0,
        "documents": 0,
        "free_pdfs": 0,
        "purchase_required": 0,
        "no_documents": 0,
        "skipped": 0,
    }

    with psycopg.connect(database_url, row_factory=dict_row) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                select
                    c.id,
                    c.courtlistener_docket_id,
                    c.source_payload
                from api.hotel_trafficking_cases c
                where c.review_status = %s
                  and (%s::bigint is null or c.id = %s)
                  and not (c.source_payload ? 'courtlistenerCaseDocumentsNoDetailsAt')
                  and not exists (
                    select 1
                    from api.hotel_trafficking_case_documents doc
                    where doc.case_id = c.id
                  )
                order by c.date_filed desc nulls last, c.id
                limit %s
                """,
                (review_status, case_id, case_id, limit),
            )
            rows = cursor.fetchall()
            counts["candidates"] = len(rows)

            for row in rows:
                docket_id = row["courtlistener_docket_id"]
                if not isinstance(docket_id, int):
                    counts["skipped"] += 1
                    continue

                document_records = fetch_case_document_records_for_docket(
                    docket_id,
                    token,
                    max_retries=max_retries,
                    retry_backoff_seconds=retry_backoff_seconds,
                    max_rate_limit_wait_seconds=max_rate_limit_wait_seconds,
                )
                if not document_records:
                    source_payload = dict(row["source_payload"] or {})
                    source_payload["courtlistenerCaseDocumentsNoDetailsAt"] = "attempted"
                    cursor.execute(
                        """
                        update api.hotel_trafficking_cases
                        set
                            source_payload = %s,
                            last_seen_at = now(),
                            updated_at = now()
                        where id = %s
                        """,
                        (Jsonb(source_payload), row["id"]),
                    )
                    counts["no_documents"] += 1
                    if delay_seconds > 0:
                        sleep(delay_seconds)
                    continue

                saved_for_case = 0
                for document_record in document_records:
                    cursor.execute(
                        """
                        insert into api.hotel_trafficking_case_documents (
                            case_id,
                            courtlistener_docket_id,
                            docket_entry_id,
                            recap_document_id,
                            entry_number,
                            document_number,
                            document_type,
                            document_title,
                            date_filed,
                            pdf_url,
                            is_available_free,
                            is_purchase_required,
                            purchase_url,
                            source_payload
                        )
                        values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        on conflict (case_id, document_type, docket_entry_id, recap_document_id)
                        do update set
                            document_number = excluded.document_number,
                            document_title = excluded.document_title,
                            date_filed = excluded.date_filed,
                            pdf_url = excluded.pdf_url,
                            is_available_free = excluded.is_available_free,
                            is_purchase_required = excluded.is_purchase_required,
                            purchase_url = excluded.purchase_url,
                            source_payload = excluded.source_payload,
                            updated_at = now()
                        """,
                        (
                            row["id"],
                            document_record["courtlistener_docket_id"],
                            document_record["docket_entry_id"],
                            document_record["recap_document_id"],
                            document_record["entry_number"],
                            document_record["document_number"],
                            document_record["document_type"],
                            document_record["document_title"],
                            document_record["date_filed"],
                            document_record["pdf_url"],
                            document_record["is_available_free"],
                            document_record["is_purchase_required"],
                            document_record["purchase_url"],
                            Jsonb(document_record["source_payload"]),
                        ),
                    )
                    counts["documents"] += 1
                    saved_for_case += 1
                    if document_record["is_available_free"]:
                        counts["free_pdfs"] += 1
                    if document_record["is_purchase_required"]:
                        counts["purchase_required"] += 1

                if saved_for_case:
                    counts["cases_with_documents"] += 1

                if delay_seconds > 0:
                    sleep(delay_seconds)

    return counts


def enrich_existing_case_related_districts_in_db(
    database_url: str,
    token: str,
    *,
    case_id: int | None = None,
    limit: int = 10,
    delay_seconds: float = 0,
    max_retries: int = 3,
    retry_backoff_seconds: float = 60,
    max_rate_limit_wait_seconds: float = 300,
) -> dict[str, int]:
    import psycopg
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb

    counts = {
        "candidates": 0,
        "enriched_cases": 0,
        "no_related_districts": 0,
        "skipped": 0,
    }

    with psycopg.connect(database_url, row_factory=dict_row) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                select
                    id,
                    courtlistener_docket_id,
                    source_payload
                from api.hotel_trafficking_cases
                where (
                    related_districts_text is null
                    or plaintiffs is null
                    or plaintiffs_by_district is null
                )
                  and (%s::bigint is null or id = %s)
                  and not (source_payload ? 'courtlistenerRelatedFilingNoDetailsAt')
                  and (
                    district_code = 'jpml'
                    or case_name ilike '%%MDL%%'
                    or case_name ilike 'IN RE:%%'
                    or case_number ilike '%%MDL%%'
                    or source_payload::text ilike '%%transfer%%'
                  )
                  and (
                    case_name ilike '%%hotel%%'
                    or case_name ilike '%%motel%%'
                    or case_name ilike '%%inn%%'
                    or case_name ilike '%%wyndham%%'
                    or case_name ilike '%%red roof%%'
                    or case_name ilike '%%g6 hospitality%%'
                    or case_name ilike '%%choice hotels%%'
                  )
                order by id
                limit %s
                """,
                (case_id, case_id, limit),
            )
            rows = cursor.fetchall()
            counts["candidates"] = len(rows)

            for row in rows:
                docket_id = row["courtlistener_docket_id"]
                if not isinstance(docket_id, int):
                    counts["skipped"] += 1
                    continue

                filing_details = fetch_related_filing_details_for_docket(
                    docket_id,
                    token,
                    max_retries=max_retries,
                    retry_backoff_seconds=retry_backoff_seconds,
                    max_rate_limit_wait_seconds=max_rate_limit_wait_seconds,
                )
                related_text = filing_details.get("relatedDistrictsText")
                plaintiffs = filing_details.get("plaintiffs")
                plaintiffs_by_district = filing_details.get("plaintiffsByDistrict") or []
                if not related_text:
                    source_payload = dict(row["source_payload"] or {})
                    source_payload["courtlistenerRelatedFilingNoDetailsAt"] = "attempted"
                    cursor.execute(
                        """
                        update api.hotel_trafficking_cases
                        set
                            source_payload = %s,
                            last_seen_at = now(),
                            updated_at = now()
                        where id = %s
                        """,
                        (Jsonb(source_payload), row["id"]),
                    )
                    counts["no_related_districts"] += 1
                    if delay_seconds > 0:
                        sleep(delay_seconds)
                    continue

                source_payload = dict(row["source_payload"] or {})
                source_payload.update(filing_details)
                cursor.execute(
                    """
                    update api.hotel_trafficking_cases
                    set
                        related_districts_text = %s,
                        plaintiffs = %s,
                        plaintiffs_by_district = %s,
                        source_payload = %s,
                        last_seen_at = now(),
                        updated_at = now()
                    where id = %s
                    """,
                    (
                        related_text,
                        plaintiffs,
                        Jsonb(plaintiffs_by_district),
                        Jsonb(source_payload),
                        row["id"],
                    ),
                )
                counts["enriched_cases"] += 1
                if delay_seconds > 0:
                    sleep(delay_seconds)

    return counts


def needed_enrichment_job_types(case_row: dict[str, Any]) -> list[str]:
    source_payload = dict(case_row.get("source_payload") or {})
    jobs: list[str] = []

    if (
        not case_row.get("has_party_defendants")
        and "courtlistenerPartiesNoDefendantsAt" not in source_payload
    ):
        jobs.append("defendants")

    if (
        case_row.get("has_party_defendants")
        and not case_row.get("has_attorneys")
        and "courtlistenerDefendantAttorneysNoDetailsAt" not in source_payload
    ):
        jobs.append("attorneys")

    if (
        not case_row.get("has_documents")
        and "courtlistenerCaseDocumentsNoDetailsAt" not in source_payload
    ):
        jobs.append("documents")

    if (
        (
            case_row.get("related_districts_text") is None
            or case_row.get("plaintiffs") is None
            or case_row.get("plaintiffs_by_district") is None
        )
        and "courtlistenerRelatedFilingNoDetailsAt" not in source_payload
        and case_looks_like_related_district_candidate(case_row)
    ):
        jobs.append("related_districts")

    if "courtlistenerPartyCaseTypeClassifiedAt" not in source_payload:
        jobs.append("party_case_type")

    return jobs


def seed_courtlistener_enrichment_jobs_in_db(
    database_url: str,
    *,
    review_status: str = "likely_relevant",
    case_id: int | None = None,
    limit: int | None = None,
) -> dict[str, int]:
    import psycopg

    counts = {"cases": 0, "jobs_inserted": 0, "jobs_existing": 0, "jobs_pruned": 0}
    limit_clause = "" if limit is None else "limit %s"
    params: list[Any] = [review_status, case_id, case_id]
    if limit is not None:
        params.append(limit)

    with psycopg.connect(database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                select
                    c.id,
                    c.case_name,
                    c.case_number,
                    c.district_code,
                    c.source_payload,
                    c.related_districts_text,
                    c.plaintiffs,
                    c.plaintiffs_by_district,
                    exists (
                        select 1
                        from api.hotel_trafficking_defendants d
                        where d.case_id = c.id
                          and d.source = 'courtlistener_parties'
                    ) as has_party_defendants,
                    exists (
                        select 1
                        from api.hotel_trafficking_defendant_attorneys a
                        where a.case_id = c.id
                    ) as has_attorneys,
                    exists (
                        select 1
                        from api.hotel_trafficking_case_documents doc
                        where doc.case_id = c.id
                    ) as has_documents
                from api.hotel_trafficking_cases c
                where c.review_status = %s
                  and (%s::bigint is null or c.id = %s)
                order by c.date_filed desc nulls last, c.id
                {limit_clause}
                """,
                params,
            )
            rows = cursor.fetchall()
            counts["cases"] = len(rows)

            for row in rows:
                current_case = {
                    "id": row[0],
                    "case_name": row[1],
                    "case_number": row[2],
                    "district_code": row[3],
                    "source_payload": row[4],
                    "related_districts_text": row[5],
                    "plaintiffs": row[6],
                    "plaintiffs_by_district": row[7],
                    "has_party_defendants": row[8],
                    "has_attorneys": row[9],
                    "has_documents": row[10],
                }
                needed_job_types = needed_enrichment_job_types(current_case)
                for job_type in needed_job_types:
                    cursor.execute(
                        """
                        insert into api.courtlistener_enrichment_jobs (
                            case_id,
                            job_type,
                            status,
                            run_after
                        )
                        values (%s, %s, 'pending', now())
                        on conflict (case_id, job_type) do nothing
                        """,
                        (current_case["id"], job_type),
                    )
                    if cursor.rowcount:
                        counts["jobs_inserted"] += 1
                    else:
                        counts["jobs_existing"] += 1
                for job_type in set(ENRICHMENT_JOB_TYPES) - set(needed_job_types):
                    cursor.execute(
                        """
                        update api.courtlistener_enrichment_jobs
                        set
                            status = 'done',
                            completed_at = now(),
                            locked_at = null,
                            locked_by = null,
                            last_error = 'No longer needed when queue was seeded',
                            updated_at = now()
                        where case_id = %s
                          and job_type = %s
                          and status in ('pending', 'deferred', 'running')
                        """,
                        (current_case["id"], job_type),
                    )
                    counts["jobs_pruned"] += cursor.rowcount

    return counts


def mark_enrichment_job_done(cursor: Any, job_id: int) -> None:
    cursor.execute(
        """
        update api.courtlistener_enrichment_jobs
        set
            status = 'done',
            completed_at = now(),
            locked_at = null,
            locked_by = null,
            last_error = null,
            updated_at = now()
        where id = %s
        """,
        (job_id,),
    )


def mark_enrichment_job_deferred(
    cursor: Any,
    job_id: int,
    error: CourtListenerRateLimitDeferred,
) -> None:
    cursor.execute(
        """
        update api.courtlistener_enrichment_jobs
        set
            status = 'deferred',
            run_after = now() + (%s * interval '1 second'),
            attempts = attempts + 1,
            last_wait_seconds = %s,
            last_error = %s,
            locked_at = null,
            locked_by = null,
            updated_at = now()
        where id = %s
        """,
        (error.wait_seconds, error.wait_seconds, str(error), job_id),
    )


def mark_enrichment_job_failed(cursor: Any, job_id: int, error: Exception) -> None:
    cursor.execute(
        """
        update api.courtlistener_enrichment_jobs
        set
            status = 'failed',
            attempts = attempts + 1,
            last_error = %s,
            locked_at = null,
            locked_by = null,
            updated_at = now()
        where id = %s
        """,
        (str(error), job_id),
    )


def run_single_enrichment_job(
    database_url: str,
    token: str,
    *,
    case_id: int,
    job_type: str,
    review_status: str,
    max_retries: int,
    retry_backoff_seconds: float,
    max_rate_limit_wait_seconds: float,
) -> dict[str, int]:
    if job_type == "defendants":
        return enrich_existing_case_defendants_in_db(
            database_url,
            token,
            review_status=review_status,
            case_id=case_id,
            limit=1,
            delay_seconds=0,
            max_retries=max_retries,
            retry_backoff_seconds=retry_backoff_seconds,
            max_rate_limit_wait_seconds=max_rate_limit_wait_seconds,
        )
    if job_type == "attorneys":
        return enrich_existing_defendant_attorneys_in_db(
            database_url,
            token,
            review_status=review_status,
            case_id=case_id,
            limit=1,
            delay_seconds=0,
            max_retries=max_retries,
            retry_backoff_seconds=retry_backoff_seconds,
            max_rate_limit_wait_seconds=max_rate_limit_wait_seconds,
        )
    if job_type == "documents":
        return enrich_existing_case_documents_in_db(
            database_url,
            token,
            review_status=review_status,
            case_id=case_id,
            limit=1,
            delay_seconds=0,
            max_retries=max_retries,
            retry_backoff_seconds=retry_backoff_seconds,
            max_rate_limit_wait_seconds=max_rate_limit_wait_seconds,
        )
    if job_type == "related_districts":
        return enrich_existing_case_related_districts_in_db(
            database_url,
            token,
            case_id=case_id,
            limit=1,
            delay_seconds=0,
            max_retries=max_retries,
            retry_backoff_seconds=retry_backoff_seconds,
            max_rate_limit_wait_seconds=max_rate_limit_wait_seconds,
        )
    if job_type == "party_case_type":
        import psycopg
        from psycopg.rows import dict_row

        with psycopg.connect(database_url, row_factory=dict_row) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    select id, case_name
                    from api.hotel_trafficking_cases
                    where id = %s
                    """,
                    (case_id,),
                )
                row = cursor.fetchone()
                if not row:
                    return {"skipped": 1}
                update_existing_party_case_type_for_case(
                    cursor,
                    case_id=row["id"],
                    case_name=row["case_name"],
                )
        return {"classified": 1}

    raise ValueError(f"Unknown enrichment job type: {job_type}")


def run_courtlistener_enrichment_queue_in_db(
    database_url: str,
    token: str,
    *,
    review_status: str = "likely_relevant",
    limit: int = 10,
    worker_id: str = "local",
    delay_seconds: float = 0,
    max_retries: int = 2,
    retry_backoff_seconds: float = 60,
    max_rate_limit_wait_seconds: float = 300,
) -> dict[str, Any]:
    import psycopg
    from psycopg.rows import dict_row

    counts: dict[str, Any] = {
        "jobs_claimed": 0,
        "jobs_done": 0,
        "jobs_deferred": 0,
        "jobs_failed": 0,
        "jobs_skipped": 0,
        "details": {},
    }

    with psycopg.connect(database_url, row_factory=dict_row) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                select id, case_id, job_type
                from api.courtlistener_enrichment_jobs
                where (
                    (status in ('pending', 'deferred') and run_after <= now())
                    or (status = 'running' and locked_at < now() - interval '30 minutes')
                )
                order by run_after, id
                limit %s
                for update skip locked
                """,
                (limit,),
            )
            jobs = cursor.fetchall()
            counts["jobs_claimed"] = len(jobs)
            for job in jobs:
                cursor.execute(
                    """
                    update api.courtlistener_enrichment_jobs
                    set
                        status = 'running',
                        locked_at = now(),
                        locked_by = %s,
                        updated_at = now()
                    where id = %s
                    """,
                    (worker_id, job["id"]),
                )

    for job in jobs:
        job_id = job["id"]
        job_type = job["job_type"]
        try:
            result = run_single_enrichment_job(
                database_url,
                token,
                case_id=job["case_id"],
                job_type=job_type,
                review_status=review_status,
                max_retries=max_retries,
                retry_backoff_seconds=retry_backoff_seconds,
                max_rate_limit_wait_seconds=max_rate_limit_wait_seconds,
            )
            counts["details"].setdefault(job_type, {})
            for key, value in result.items():
                if isinstance(value, int):
                    counts["details"][job_type][key] = (
                        counts["details"][job_type].get(key, 0) + value
                    )
            with psycopg.connect(database_url) as connection:
                with connection.cursor() as cursor:
                    mark_enrichment_job_done(cursor, job_id)
            counts["jobs_done"] += 1
        except CourtListenerRateLimitDeferred as error:
            with psycopg.connect(database_url) as connection:
                with connection.cursor() as cursor:
                    mark_enrichment_job_deferred(cursor, job_id, error)
            counts["jobs_deferred"] += 1
        except Exception as error:
            with psycopg.connect(database_url) as connection:
                with connection.cursor() as cursor:
                    mark_enrichment_job_failed(cursor, job_id, error)
            counts["jobs_failed"] += 1

        if delay_seconds > 0:
            sleep(delay_seconds)

    return counts


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Search CourtListener RECAP dockets and extract hotel case fields."
    )
    parser.add_argument(
        "--query",
        default="hotel trafficking",
        help="CourtListener search query. Default: 'hotel trafficking'.",
    )
    parser.add_argument(
        "--type",
        default="r",
        choices=("r", "o", "rd"),
        help="CourtListener search type. Use 'r' for dockets/cases. Default: r.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=20,
        help="Maximum results to print from the first page. Default: 20.",
    )
    parser.add_argument(
        "--token",
        default=os.getenv("COURTLISTENER_TOKEN"),
        help="CourtListener API token. Defaults to COURTLISTENER_TOKEN.",
    )
    parser.add_argument(
        "--code-sections-xlsx",
        help="Path to the penal code reference workbook. If set, searches by Code Section.",
    )
    parser.add_argument(
        "--discover-bulk-dockets",
        help="Path or URL to a CourtListener dockets CSV/CSV.BZ2 bulk file to scan for candidate cases.",
    )
    parser.add_argument(
        "--bulk-discovery-mode",
        default="strict",
        choices=BULK_DISCOVERY_MODES,
        help=(
            "Bulk docket filter mode. strict=hotel and trafficking; "
            "trafficking=all trafficking/TVPRA; hotel=all hotel/motel; "
            "broad=either hotel or trafficking; code_sections=Excel code matches; "
            "comprehensive=trafficking or Excel code matches. "
            "Default: strict."
        ),
    )
    parser.add_argument(
        "--skip-candidates",
        type=int,
        default=0,
        help="Skip this many matching bulk candidates before collecting the current batch.",
    )
    parser.add_argument(
        "--bulk-progress-every-rows",
        type=int,
        default=250000,
        help="Print bulk scan progress every N CSV rows. Use 0 to disable. Default: 250000.",
    )
    parser.add_argument(
        "--code-section-only",
        action="store_true",
        help="Search each code section by itself instead of combining it with phrases.",
    )
    parser.add_argument(
        "--include-all-code-categories",
        action="store_true",
        help="Include every code-section category from the workbook, not only trafficking-focused categories.",
    )
    parser.add_argument(
        "--limit-per-query",
        type=int,
        default=10,
        help="Maximum results per generated code-section query. Default: 10.",
    )
    parser.add_argument(
        "--max-queries",
        type=int,
        help="Safety limit for generated code-section queries.",
    )
    parser.add_argument(
        "--skip-queries",
        type=int,
        default=0,
        help="Skip this many generated code-section queries before running a batch.",
    )
    parser.add_argument(
        "--delay-seconds",
        type=float,
        default=2,
        help="Delay between CourtListener requests when using --code-sections-xlsx.",
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=3,
        help="Maximum retries when CourtListener returns 429 rate limit. Default: 3.",
    )
    parser.add_argument(
        "--retry-backoff-seconds",
        type=float,
        default=60,
        help="Fallback wait time for 429 responses without Retry-After. Default: 60.",
    )
    parser.add_argument(
        "--max-rate-limit-wait-seconds",
        type=float,
        default=300,
        help="Skip a parties lookup if Retry-After exceeds this many seconds. Default: 300.",
    )
    parser.add_argument(
        "--print-queries-only",
        action="store_true",
        help="Print generated code-section queries without calling CourtListener.",
    )
    parser.add_argument(
        "--include-parties",
        action="store_true",
        help="Fetch /parties/ for each docket and include real defendants.",
    )
    parser.add_argument(
        "--output-json",
        help="Write results to this JSON file instead of printing the full payload.",
    )
    parser.add_argument(
        "--search-state-json",
        help="Write/read a CourtListener search cursor state JSON file.",
    )
    parser.add_argument(
        "--resume-search-state",
        action="store_true",
        help="Resume a CourtListener search from nextUrl in --search-state-json.",
    )
    parser.add_argument(
        "--import-json",
        help="Import a previously saved CourtListener JSON file into Postgres.",
    )
    parser.add_argument(
        "--normalize-defendants",
        action="store_true",
        help="Populate defendant group/alias suggestions from existing DB defendants.",
    )
    parser.add_argument(
        "--classify-party-case-types",
        action="store_true",
        help="Populate party_case_type for existing DB cases without calling CourtListener.",
    )
    parser.add_argument(
        "--enrich-db-defendants",
        action="store_true",
        help="Fetch real CourtListener parties for existing DB cases missing real defendants.",
    )
    parser.add_argument(
        "--enrich-related-districts",
        action="store_true",
        help="Fetch docket entries for existing DB cases and fill related_districts_text.",
    )
    parser.add_argument(
        "--enrich-defendant-attorneys",
        action="store_true",
        help="Fetch CourtListener attorney details for existing DB case defendants.",
    )
    parser.add_argument(
        "--enrich-case-documents",
        action="store_true",
        help="Fetch complaint and Rule 30(b)(6) docket document metadata for existing DB cases.",
    )
    parser.add_argument(
        "--enrich-case-bundle",
        action="store_true",
        help="Run all case enrichment steps for existing DB cases: defendants, attorneys, documents, related districts, and party type.",
    )
    parser.add_argument(
        "--seed-enrichment-queue",
        action="store_true",
        help="Create pending CourtListener enrichment jobs for existing DB cases.",
    )
    parser.add_argument(
        "--seed-enrichment-queue-after-import",
        action="store_true",
        help="After saving imported results to DB, seed the enrichment queue for likely relevant cases.",
    )
    parser.add_argument(
        "--run-enrichment-queue",
        action="store_true",
        help="Process due CourtListener enrichment jobs from the DB queue.",
    )
    parser.add_argument(
        "--seed-search-queue",
        action="store_true",
        help="Create pending CourtListener search jobs in Postgres.",
    )
    parser.add_argument(
        "--run-search-queue",
        action="store_true",
        help="Process due CourtListener search jobs from Postgres, saving cursors in DB.",
    )
    parser.add_argument(
        "--search-job-query",
        action="append",
        default=[],
        help="Query to seed into api.courtlistener_search_jobs. Can be passed more than once.",
    )
    parser.add_argument(
        "--search-job-limit",
        type=int,
        default=1,
        help="Maximum CourtListener search jobs to process in one queue run. Default: 1.",
    )
    parser.add_argument(
        "--queue-worker-id",
        default="local",
        help="Worker label stored while processing queue jobs. Default: local.",
    )
    parser.add_argument(
        "--enrich-limit",
        type=int,
        default=25,
        help="Maximum existing DB cases to enrich in one run. Default: 25.",
    )
    parser.add_argument(
        "--enrich-case-id",
        type=int,
        help="Enrich only this local api.hotel_trafficking_cases.id.",
    )
    parser.add_argument(
        "--enrich-review-status",
        default="likely_relevant",
        choices=("likely_relevant", "needs_review", "rejected"),
        help="Review status to select for DB defendant enrichment. Default: likely_relevant.",
    )
    parser.add_argument(
        "--save-to-db",
        action="store_true",
        help="Import the current search results into Postgres after extraction.",
    )
    parser.add_argument(
        "--database-url",
        default=os.getenv("DATABASE_URL"),
        help="Postgres URL. Defaults to DATABASE_URL.",
    )
    return parser


def main() -> None:
    args = build_parser().parse_args()
    args.token = normalize_api_token(args.token)

    if args.resume_search_state and not args.search_state_json:
        raise SystemExit("Use --search-state-json when passing --resume-search-state.")

    if args.normalize_defendants:
        if not args.database_url:
            raise SystemExit("Missing database URL. Set DATABASE_URL or pass --database-url.")
        counts = normalize_existing_defendants_in_db(args.database_url)
        print(json.dumps(counts, indent=2, ensure_ascii=False))
        return

    if args.classify_party_case_types:
        if not args.database_url:
            raise SystemExit("Missing database URL. Set DATABASE_URL or pass --database-url.")
        counts = classify_existing_party_case_types_in_db(args.database_url)
        print(json.dumps(counts, indent=2, ensure_ascii=False))
        return

    if args.seed_search_queue:
        if not args.database_url:
            raise SystemExit("Missing database URL. Set DATABASE_URL or pass --database-url.")
        queries = args.search_job_query or [args.query]
        counts = seed_courtlistener_search_jobs_in_db(
            args.database_url,
            queries,
            result_type=args.type,
        )
        print(json.dumps(counts, indent=2, ensure_ascii=False))
        return

    if args.run_search_queue:
        if not args.database_url:
            raise SystemExit("Missing database URL. Set DATABASE_URL or pass --database-url.")
        if not args.token:
            raise SystemExit(
                "Missing CourtListener token. Set COURTLISTENER_TOKEN or pass --token."
            )
        counts = run_courtlistener_search_queue_in_db(
            args.database_url,
            args.token,
            job_limit=args.search_job_limit,
            result_limit=args.limit,
            worker_id=args.queue_worker_id,
            max_retries=args.max_retries,
            retry_backoff_seconds=args.retry_backoff_seconds,
            max_rate_limit_wait_seconds=args.max_rate_limit_wait_seconds,
        )
        print(json.dumps(counts, indent=2, ensure_ascii=False))
        return

    if args.seed_enrichment_queue:
        if not args.database_url:
            raise SystemExit("Missing database URL. Set DATABASE_URL or pass --database-url.")
        counts = seed_courtlistener_enrichment_jobs_in_db(
            args.database_url,
            review_status=args.enrich_review_status,
            case_id=args.enrich_case_id,
            limit=args.enrich_limit,
        )
        print(json.dumps(counts, indent=2, ensure_ascii=False))
        return

    if args.run_enrichment_queue:
        if not args.database_url:
            raise SystemExit("Missing database URL. Set DATABASE_URL or pass --database-url.")
        if not args.token:
            raise SystemExit(
                "Missing CourtListener token. Set COURTLISTENER_TOKEN or pass --token."
            )
        counts = run_courtlistener_enrichment_queue_in_db(
            args.database_url,
            args.token,
            review_status=args.enrich_review_status,
            limit=args.enrich_limit,
            worker_id=args.queue_worker_id,
            delay_seconds=args.delay_seconds,
            max_retries=args.max_retries,
            retry_backoff_seconds=args.retry_backoff_seconds,
            max_rate_limit_wait_seconds=args.max_rate_limit_wait_seconds,
        )
        print(json.dumps(counts, indent=2, ensure_ascii=False))
        return

    if args.enrich_db_defendants:
        if not args.database_url:
            raise SystemExit("Missing database URL. Set DATABASE_URL or pass --database-url.")
        if not args.token:
            raise SystemExit(
                "Missing CourtListener token. Set COURTLISTENER_TOKEN or pass --token."
            )
        counts = enrich_existing_case_defendants_in_db(
            args.database_url,
            args.token,
            review_status=args.enrich_review_status,
            limit=args.enrich_limit,
            delay_seconds=args.delay_seconds,
            max_retries=args.max_retries,
            retry_backoff_seconds=args.retry_backoff_seconds,
            max_rate_limit_wait_seconds=args.max_rate_limit_wait_seconds,
        )
        print(json.dumps(counts, indent=2, ensure_ascii=False))
        return

    if args.enrich_case_bundle:
        if not args.database_url:
            raise SystemExit("Missing database URL. Set DATABASE_URL or pass --database-url.")
        if not args.token:
            raise SystemExit(
                "Missing CourtListener token. Set COURTLISTENER_TOKEN or pass --token."
            )
        counts = enrich_existing_case_bundle_in_db(
            args.database_url,
            args.token,
            review_status=args.enrich_review_status,
            case_id=args.enrich_case_id,
            limit=args.enrich_limit,
            delay_seconds=args.delay_seconds,
            max_retries=args.max_retries,
            retry_backoff_seconds=args.retry_backoff_seconds,
            max_rate_limit_wait_seconds=args.max_rate_limit_wait_seconds,
        )
        print(json.dumps(counts, indent=2, ensure_ascii=False))
        return

    if args.enrich_related_districts:
        if not args.database_url:
            raise SystemExit("Missing database URL. Set DATABASE_URL or pass --database-url.")
        if not args.token:
            raise SystemExit(
                "Missing CourtListener token. Set COURTLISTENER_TOKEN or pass --token."
            )
        counts = enrich_existing_case_related_districts_in_db(
            args.database_url,
            args.token,
            limit=args.enrich_limit,
            delay_seconds=args.delay_seconds,
            max_retries=args.max_retries,
            retry_backoff_seconds=args.retry_backoff_seconds,
            max_rate_limit_wait_seconds=args.max_rate_limit_wait_seconds,
        )
        print(json.dumps(counts, indent=2, ensure_ascii=False))
        return

    if args.enrich_defendant_attorneys:
        if not args.database_url:
            raise SystemExit("Missing database URL. Set DATABASE_URL or pass --database-url.")
        if not args.token:
            raise SystemExit(
                "Missing CourtListener token. Set COURTLISTENER_TOKEN or pass --token."
            )
        counts = enrich_existing_defendant_attorneys_in_db(
            args.database_url,
            args.token,
            review_status=args.enrich_review_status,
            case_id=args.enrich_case_id,
            limit=args.enrich_limit,
            delay_seconds=args.delay_seconds,
            max_retries=args.max_retries,
            retry_backoff_seconds=args.retry_backoff_seconds,
            max_rate_limit_wait_seconds=args.max_rate_limit_wait_seconds,
        )
        print(json.dumps(counts, indent=2, ensure_ascii=False))
        return

    if args.enrich_case_documents:
        if not args.database_url:
            raise SystemExit("Missing database URL. Set DATABASE_URL or pass --database-url.")
        if not args.token:
            raise SystemExit(
                "Missing CourtListener token. Set COURTLISTENER_TOKEN or pass --token."
            )
        counts = enrich_existing_case_documents_in_db(
            args.database_url,
            args.token,
            review_status=args.enrich_review_status,
            case_id=args.enrich_case_id,
            limit=args.enrich_limit,
            delay_seconds=args.delay_seconds,
            max_retries=args.max_retries,
            retry_backoff_seconds=args.retry_backoff_seconds,
            max_rate_limit_wait_seconds=args.max_rate_limit_wait_seconds,
        )
        print(json.dumps(counts, indent=2, ensure_ascii=False))
        return

    if args.import_json:
        if not args.database_url:
            raise SystemExit("Missing database URL. Set DATABASE_URL or pass --database-url.")
        results = load_json_results(args.import_json)
        counts = import_results_to_db(results, args.database_url)
        print(json.dumps(counts, indent=2, ensure_ascii=False))
        return

    if not args.token and not args.print_queries_only and not args.discover_bulk_dockets:
        raise SystemExit(
            "Missing CourtListener token. Set COURTLISTENER_TOKEN or pass --token."
        )

    if args.discover_bulk_dockets:
        code_section_references = []
        if args.code_sections_xlsx:
            code_section_references = load_code_section_references(
                args.code_sections_xlsx,
                include_all_categories=args.include_all_code_categories,
            )
        summaries = discover_bulk_docket_candidates(
            args.discover_bulk_dockets,
            limit=args.limit,
            skip_candidates=args.skip_candidates,
            discovery_mode=args.bulk_discovery_mode,
            code_section_references=code_section_references,
            progress_every_rows=args.bulk_progress_every_rows,
        )
    elif args.code_sections_xlsx:
        references = load_code_section_references(
            args.code_sections_xlsx,
            include_all_categories=args.include_all_code_categories,
        )
        query_specs = build_code_section_queries(
            references,
            search_phrases=() if args.code_section_only else CODE_SECTION_SEARCH_PHRASES,
        )
        query_specs = select_query_batch(
            query_specs,
            skip=args.skip_queries,
            limit=args.max_queries,
        )
        if args.print_queries_only:
            summaries = query_specs
        else:
            summaries = search_code_section_queries(
                query_specs,
                args.token,
                result_type=args.type,
                limit_per_query=args.limit_per_query,
                max_queries=None,
                delay_seconds=args.delay_seconds,
                max_retries=args.max_retries,
                retry_backoff_seconds=args.retry_backoff_seconds,
                include_parties=args.include_parties,
                max_rate_limit_wait_seconds=args.max_rate_limit_wait_seconds,
            )
    else:
        summaries = search_courtlistener(
            args.query,
            args.token,
            result_type=args.type,
            limit=args.limit,
            max_retries=args.max_retries,
            retry_backoff_seconds=args.retry_backoff_seconds,
            max_rate_limit_wait_seconds=args.max_rate_limit_wait_seconds,
            search_state_path=args.search_state_json,
            resume_search_state=args.resume_search_state,
        )
        if args.include_parties:
            enriched_summaries = []
            for summary in summaries:
                enriched_summaries.append(
                    enrich_summary_with_defendants(
                        summary,
                        args.token,
                        max_retries=args.max_retries,
                        retry_backoff_seconds=args.retry_backoff_seconds,
                        max_rate_limit_wait_seconds=args.max_rate_limit_wait_seconds,
                    )
                )
                if args.delay_seconds > 0:
                    sleep(args.delay_seconds)
            summaries = enriched_summaries

    if args.output_json:
        write_json_output(summaries, args.output_json)
        print(f"Wrote {len(summaries)} results to {args.output_json}", file=sys.stderr)

    if args.save_to_db:
        if not args.database_url:
            raise SystemExit("Missing database URL. Set DATABASE_URL or pass --database-url.")
        counts = import_results_to_db(summaries, args.database_url)
        if args.seed_enrichment_queue_after_import:
            queue_counts = seed_courtlistener_enrichment_jobs_in_db(
                args.database_url,
                review_status="likely_relevant",
                limit=None,
            )
            counts["queue_cases"] = queue_counts["cases"]
            counts["queue_jobs_inserted"] = queue_counts["jobs_inserted"]
            counts["queue_jobs_existing"] = queue_counts["jobs_existing"]
            counts["queue_jobs_pruned"] = queue_counts["jobs_pruned"]
        print(json.dumps(counts, indent=2, ensure_ascii=False))
    elif not args.output_json:
        print(json.dumps(summaries, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
