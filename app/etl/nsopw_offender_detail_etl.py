from __future__ import annotations

import argparse
import logging
import os
import re
import time
from dataclasses import dataclass
from html import unescape
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qs, urlencode, urljoin, urlparse
from xml.etree import ElementTree

import psycopg
import requests
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.etl.nsopw_zip_etl import DEFAULT_DATABASE_URL, RequestThrottle, is_cloudflare_challenge


DEFAULT_LIMIT = 50
DEFAULT_DELAY_SECONDS = 10.0
DEFAULT_CONNECT_TIMEOUT_SECONDS = 10.0
MAX_HTML_BYTES = 5_000_000
MAX_XML_BYTES = 2_000_000
CONDITIONS_OF_USE_STATUS = "conditions_of_use"
TEXAS_DOMAIN = "sor.dps.texas.gov"
MINNESOTA_DOMAIN = "coms.doc.state.mn.us"
LABEL_KEY_OVERRIDES = {
    "Also Known As Names": "aliases",
    "Offense Statute(s)": "offense_statutes",
}


@dataclass(frozen=True)
class OffenderDetailJob:
    id: int
    offender_uri: str
    jurisdiction_id: str | None
    full_name: str | None


@dataclass(frozen=True)
class StoredProfileJob(OffenderDetailJob):
    profile_raw_html: str
    profile_payload: dict[str, Any]


class DetailMetadataParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.title_parts: list[str] = []
        self.meta: dict[str, str] = {}
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {name.lower(): value for name, value in attrs if value is not None}

        if tag.lower() == "title":
            self._in_title = True
            return

        if tag.lower() != "meta":
            return

        key = attr_map.get("name") or attr_map.get("property")
        content = attr_map.get("content")
        if key and content:
            self.meta[key.strip()] = content.strip()

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            text = data.strip()
            if text:
                self.title_parts.append(text)

    @property
    def title(self) -> str | None:
        title = " ".join(self.title_parts).strip()
        return title or None


def class_list(attrs: list[tuple[str, str | None]]) -> set[str]:
    attr_map = {name.lower(): value for name, value in attrs if value is not None}
    return set((attr_map.get("class") or "").split())


def attr_map(attrs: list[tuple[str, str | None]]) -> dict[str, str]:
    return {name.lower(): value for name, value in attrs if value is not None}


def clean_text(value: str) -> str | None:
    normalized = unescape(value).replace("\xa0", " ")
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return normalized or None


def clean_lines(value: str) -> list[str]:
    normalized = unescape(value).replace("\xa0", " ")
    lines = []
    for line in normalized.splitlines():
        cleaned = re.sub(r"\s+", " ", line).strip()
        if cleaned:
            lines.append(cleaned)
    return lines


def snake_case_label(label: str) -> str:
    if label in LABEL_KEY_OVERRIDES:
        return LABEL_KEY_OVERRIDES[label]

    key = unescape(label).lower()
    key = key.replace("/", " ")
    key = re.sub(r"[^a-z0-9]+", "_", key)
    key = key.strip("_")
    return key or "unknown"


class MinnesotaProfileParser(HTMLParser):
    multiline_labels = {
        "registered_address",
        "law_enforcement_agency",
        "aliases",
    }

    def __init__(self, *, page_url: str | None) -> None:
        super().__init__()
        self.page_url = page_url
        self.full_name: str | None = None
        self.fields: dict[str, Any] = {}
        self.field_labels: dict[str, str] = {}
        self.mugshots: list[dict[str, str]] = []
        self._capture: str | None = None
        self._buffer: list[str] = []
        self._pending_label: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        classes = class_list(attrs)
        attrs_by_name = attr_map(attrs)

        if tag.lower() == "h3" and "pageHeader" in classes:
            self._start_capture("header")
            return

        if tag.lower() == "span" and "fontBold" in classes:
            self._start_capture("label")
            return

        if tag.lower() == "span" and "displayText" in classes:
            self._start_capture("value")
            return

        if tag.lower() == "br" and self._capture == "value":
            self._buffer.append("\n")
            return

        if tag.lower() == "img" and "mugshot" in classes:
            src = attrs_by_name.get("src")
            if not src:
                return
            normalized_src = src.replace("\\", "/")
            mugshot = {
                "src": normalized_src,
                "alt": attrs_by_name.get("alt", ""),
                "title": attrs_by_name.get("title", ""),
            }
            if self.page_url:
                mugshot["url"] = urljoin(self.page_url, normalized_src)
            self.mugshots.append(mugshot)

    def handle_endtag(self, tag: str) -> None:
        if self._capture == "header" and tag.lower() == "h3":
            self.full_name = clean_text("".join(self._buffer))
            self._end_capture()
            return

        if self._capture == "label" and tag.lower() == "span":
            self._pending_label = clean_text("".join(self._buffer))
            self._end_capture()
            return

        if self._capture == "value" and tag.lower() == "span":
            if self._pending_label:
                key = snake_case_label(self._pending_label)
                lines = clean_lines("".join(self._buffer))
                value: Any = lines if key in self.multiline_labels else " ".join(lines)
                if value:
                    self.fields[key] = value
                    self.field_labels[key] = self._pending_label
            self._pending_label = None
            self._end_capture()

    def handle_data(self, data: str) -> None:
        if self._capture:
            self._buffer.append(data)

    def _start_capture(self, mode: str) -> None:
        self._capture = mode
        self._buffer = []

    def _end_capture(self) -> None:
        self._capture = None
        self._buffer = []

    def as_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "parser": "minnesota_public_registrant_search",
            "parser_version": 1,
            "fields": self.fields,
            "field_labels": self.field_labels,
        }
        if self.full_name:
            payload["full_name"] = self.full_name
        if self.mugshots:
            payload["mugshots"] = self.mugshots

        for key, value in self.fields.items():
            payload[key] = value

        return payload


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fetch offender detail pages from api.offeders.offender_uri."
    )
    parser.add_argument("--database-url", default=os.getenv("DATABASE_URL", DEFAULT_DATABASE_URL))
    parser.add_argument("--limit", type=int, default=int(os.getenv("NSOPW_DETAIL_LIMIT", DEFAULT_LIMIT)))
    parser.add_argument("--all", action="store_true")
    parser.add_argument(
        "--delay-seconds",
        type=float,
        default=float(os.getenv("NSOPW_DETAIL_DELAY_SECONDS", str(DEFAULT_DELAY_SECONDS))),
    )
    parser.add_argument(
        "--timeout-seconds",
        type=float,
        default=float(os.getenv("NSOPW_DETAIL_TIMEOUT_SECONDS", "45")),
    )
    parser.add_argument(
        "--connect-timeout-seconds",
        type=float,
        default=float(
            os.getenv("NSOPW_DETAIL_CONNECT_TIMEOUT_SECONDS", str(DEFAULT_CONNECT_TIMEOUT_SECONDS))
        ),
        help="Timeout for opening the TCP connection before reading the response.",
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=int(os.getenv("NSOPW_DETAIL_MAX_RETRIES", "3")),
    )
    parser.add_argument(
        "--domain-failure-threshold",
        type=int,
        default=int(os.getenv("NSOPW_DETAIL_DOMAIN_FAILURE_THRESHOLD", "1")),
        help="Skip the rest of a domain in the current run after this many failed pages.",
    )
    parser.add_argument(
        "--exclude-domain",
        action="append",
        default=[],
        metavar="DOMAIN",
        help="Exclude offender_uri domains from this run. Can be used more than once.",
    )
    parser.add_argument(
        "--include-domain",
        action="append",
        default=[],
        metavar="DOMAIN",
        help="Only include offender_uri domains from this run. Can be used more than once.",
    )
    parser.add_argument(
        "--retry-failed",
        action="store_true",
        help="Include rows whose previous profile_fetch_status is failed.",
    )
    parser.add_argument(
        "--include-fetched",
        action="store_true",
        help="Refetch rows that already have profile_fetched_at.",
    )
    parser.add_argument(
        "--probe-only",
        action="store_true",
        help="Fetch sample pages and classify access/captcha behavior without writing to the database.",
    )
    parser.add_argument(
        "--parse-stored",
        action="store_true",
        help="Parse already downloaded profile_raw_html without refetching remote pages.",
    )
    parser.add_argument(
        "--reparse-stored",
        action="store_true",
        help="When used with --parse-stored, parse rows even if a parsed payload already exists.",
    )
    parser.add_argument(
        "--sample-per-domain",
        type=int,
        default=int(os.getenv("NSOPW_DETAIL_PROBE_SAMPLE_PER_DOMAIN", "1")),
        help="Rows sampled per jurisdiction/domain when using --probe-only.",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--header", action="append", default=[], metavar="NAME: VALUE")
    return parser.parse_args()


def parse_headers(header_values: list[str]) -> dict[str, str]:
    headers = {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,es;q=0.8",
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
    }

    env_headers = os.getenv("NSOPW_DETAIL_HEADERS", "")
    combined = [part.strip() for part in env_headers.splitlines() if part.strip()]
    combined.extend(header_values)

    for header in combined:
        if ":" not in header:
            raise SystemExit(f"Invalid header format: {header!r}. Use 'Name: value'.")
        name, value = header.split(":", 1)
        headers[name.strip()] = value.strip()

    return headers


def ensure_profile_columns(conn: psycopg.Connection[dict[str, Any]]) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            alter table api.offeders
                add column if not exists profile_payload jsonb not null default '{}'::jsonb,
                add column if not exists profile_raw_html text,
                add column if not exists profile_fetched_at timestamptz,
                add column if not exists profile_fetch_status text,
                add column if not exists profile_fetch_error text
            """
        )
        cur.execute(
            """
            create index if not exists idx_offeders_profile_fetch_status
            on api.offeders (profile_fetch_status)
            """
        )
        cur.execute(
            """
            create index if not exists idx_offeders_profile_fetched_at
            on api.offeders (profile_fetched_at)
            """
        )
    conn.commit()


def fetch_pending_jobs(
    conn: psycopg.Connection[dict[str, Any]],
    *,
    limit: int,
    retry_failed: bool,
    include_fetched: bool,
    included_domains: list[str],
    excluded_domains: list[str],
) -> list[OffenderDetailJob]:
    conditions = ["offender_uri is not null", "btrim(offender_uri) <> ''"]
    params: list[Any] = []

    if not include_fetched and retry_failed:
        conditions.append("(profile_fetched_at is null or profile_fetch_status = 'failed')")
    elif not include_fetched:
        conditions.append("profile_fetched_at is null")
    if not retry_failed:
        conditions.append("coalesce(profile_fetch_status, '') <> 'failed'")
    if included_domains:
        domain_conditions = []
        for domain in included_domains:
            domain_conditions.append("offender_uri ilike %s")
            params.append(f"%{domain}%")
        conditions.append(f"({' or '.join(domain_conditions)})")
    for domain in excluded_domains:
        conditions.append("offender_uri not ilike %s")
        params.append(f"%{domain}%")

    where_clause = " and ".join(conditions)
    params.append(limit)

    with conn.cursor() as cur:
        cur.execute(
            f"""
            select id, offender_uri, jurisdiction_id, full_name
            from api.offeders
            where {where_clause}
            order by id
            limit %s
            """,
            params,
        )
        rows = cur.fetchall()

    return [
        OffenderDetailJob(
            id=row["id"],
            offender_uri=row["offender_uri"],
            jurisdiction_id=row["jurisdiction_id"],
            full_name=row["full_name"],
        )
        for row in rows
    ]


def fetch_probe_jobs(
    conn: psycopg.Connection[dict[str, Any]],
    *,
    limit: int,
    sample_per_domain: int,
    included_domains: list[str],
    excluded_domains: list[str],
) -> list[OffenderDetailJob]:
    conditions = ["offender_uri is not null", "btrim(offender_uri) <> ''"]
    params: list[Any] = []

    if included_domains:
        domain_conditions = []
        for domain in included_domains:
            domain_conditions.append("offender_uri ilike %s")
            params.append(f"%{domain}%")
        conditions.append(f"({' or '.join(domain_conditions)})")
    for domain in excluded_domains:
        conditions.append("offender_uri not ilike %s")
        params.append(f"%{domain}%")

    where_clause = " and ".join(conditions)
    params.extend([sample_per_domain, limit])

    with conn.cursor() as cur:
        cur.execute(
            f"""
            with base as (
                select
                    id,
                    offender_uri,
                    jurisdiction_id,
                    full_name,
                    coalesce(
                        nullif(split_part(split_part(offender_uri, '://', 2), '/', 1), ''),
                        'unknown'
                    ) as domain
                from api.offeders
                where {where_clause}
            ),
            ranked as (
                select
                    *,
                    row_number() over (
                        partition by jurisdiction_id, lower(domain)
                        order by id
                    ) as sample_rank
                from base
            )
            select id, offender_uri, jurisdiction_id, full_name
            from ranked
            where sample_rank <= %s
            order by jurisdiction_id nulls last, domain, sample_rank
            limit %s
            """,
            params,
        )
        rows = cur.fetchall()

    return [
        OffenderDetailJob(
            id=row["id"],
            offender_uri=row["offender_uri"],
            jurisdiction_id=row["jurisdiction_id"],
            full_name=row["full_name"],
        )
        for row in rows
    ]


def fetch_stored_parse_jobs(
    conn: psycopg.Connection[dict[str, Any]],
    *,
    limit: int,
    reparse_stored: bool,
    included_domains: list[str],
    excluded_domains: list[str],
) -> list[StoredProfileJob]:
    conditions = [
        "offender_uri is not null",
        "btrim(offender_uri) <> ''",
        "profile_raw_html is not null",
        "profile_fetch_status = 'fetched'",
    ]
    params: list[Any] = []

    if not reparse_stored:
        conditions.append("not (profile_payload ? 'minnesota_profile')")

    if included_domains:
        domain_conditions = []
        for domain in included_domains:
            domain_conditions.append("offender_uri ilike %s")
            params.append(f"%{domain}%")
        conditions.append(f"({' or '.join(domain_conditions)})")
    else:
        conditions.append("offender_uri ilike %s")
        params.append(f"%{MINNESOTA_DOMAIN}%")

    for domain in excluded_domains:
        conditions.append("offender_uri not ilike %s")
        params.append(f"%{domain}%")

    where_clause = " and ".join(conditions)
    params.append(limit)

    with conn.cursor() as cur:
        cur.execute(
            f"""
            select id, offender_uri, jurisdiction_id, full_name, profile_raw_html, profile_payload
            from api.offeders
            where {where_clause}
            order by profile_fetched_at nulls last, id
            limit %s
            """,
            params,
        )
        rows = cur.fetchall()

    return [
        StoredProfileJob(
            id=row["id"],
            offender_uri=row["offender_uri"],
            jurisdiction_id=row["jurisdiction_id"],
            full_name=row["full_name"],
            profile_raw_html=row["profile_raw_html"],
            profile_payload=row["profile_payload"] or {},
        )
        for row in rows
    ]


def fetch_detail_page(
    session: requests.Session,
    *,
    job: OffenderDetailJob,
    connect_timeout_seconds: float,
    timeout_seconds: float,
    max_retries: int,
    throttle: RequestThrottle,
) -> requests.Response:
    for attempt in range(max_retries + 1):
        try:
            throttle.wait()
            response = session.get(
                job.offender_uri,
                timeout=(connect_timeout_seconds, timeout_seconds),
                allow_redirects=True,
            )

            logging.info(
                "Detail response offender_id=%s jurisdiction=%s status=%s url=%s",
                job.id,
                job.jurisdiction_id,
                response.status_code,
                response.url,
            )

            if response.status_code == 403 and is_cloudflare_challenge(response):
                raise requests.HTTPError("Cloudflare challenge", response=response)

            response.raise_for_status()
            return response

        except requests.RequestException as exc:
            if attempt >= max_retries:
                raise

            sleep_seconds = min(2**attempt, 30)
            logging.warning(
                "Temporary detail failure offender_id=%s url=%s: %s. Retry in %ss.",
                job.id,
                job.offender_uri,
                exc,
                sleep_seconds,
            )
            time.sleep(sleep_seconds)

    raise RuntimeError("unreachable retry state")


def probe_detail_page(
    session: requests.Session,
    *,
    job: OffenderDetailJob,
    connect_timeout_seconds: float,
    timeout_seconds: float,
    max_retries: int,
    throttle: RequestThrottle,
) -> requests.Response:
    for attempt in range(max_retries + 1):
        try:
            throttle.wait()
            response = session.get(
                job.offender_uri,
                timeout=(connect_timeout_seconds, timeout_seconds),
                allow_redirects=True,
            )

            logging.info(
                "Probe response offender_id=%s jurisdiction=%s status=%s url=%s",
                job.id,
                job.jurisdiction_id,
                response.status_code,
                response.url,
            )
            return response

        except requests.RequestException as exc:
            if attempt >= max_retries:
                raise

            sleep_seconds = min(2**attempt, 30)
            logging.warning(
                "Temporary probe failure offender_id=%s url=%s: %s. Retry in %ss.",
                job.id,
                job.offender_uri,
                exc,
                sleep_seconds,
            )
            time.sleep(sleep_seconds)

    raise RuntimeError("unreachable retry state")


def fetch_url(
    session: requests.Session,
    *,
    url: str,
    connect_timeout_seconds: float,
    timeout_seconds: float,
    max_retries: int,
    throttle: RequestThrottle,
    log_label: str,
) -> requests.Response:
    for attempt in range(max_retries + 1):
        try:
            throttle.wait()
            response = session.get(
                url,
                timeout=(connect_timeout_seconds, timeout_seconds),
                allow_redirects=True,
            )

            logging.info("%s response status=%s url=%s", log_label, response.status_code, response.url)

            if response.status_code == 403 and is_cloudflare_challenge(response):
                raise requests.HTTPError("Cloudflare challenge", response=response)

            response.raise_for_status()
            return response

        except requests.RequestException as exc:
            if attempt >= max_retries:
                raise

            sleep_seconds = min(2**attempt, 30)
            logging.warning("%s temporary failure url=%s: %s. Retry in %ss.", log_label, url, exc, sleep_seconds)
            time.sleep(sleep_seconds)

    raise RuntimeError("unreachable retry state")


def build_profile_payload(
    *,
    job: OffenderDetailJob,
    response: requests.Response,
    html: str,
) -> dict[str, Any]:
    parser = DetailMetadataParser()
    parser.feed(html[:200_000])

    parsed_url = urlparse(response.url)
    return {
        "source_url": job.offender_uri,
        "final_url": response.url,
        "domain": parsed_url.netloc,
        "status_code": response.status_code,
        "content_type": response.headers.get("Content-Type"),
        "content_length": len(response.content),
        "title": parser.title,
        "meta": parser.meta,
    }


def parse_minnesota_profile_html(
    html: str,
    *,
    page_url: str | None,
) -> dict[str, Any]:
    parser = MinnesotaProfileParser(page_url=page_url)
    parser.feed(html)
    payload = parser.as_payload()

    if not payload.get("fields"):
        raise ValueError("Minnesota profile parser did not find any profile fields")

    return payload


def enrich_parsed_profile_payload(
    *,
    job: OffenderDetailJob,
    payload: dict[str, Any],
    html: str,
) -> None:
    domain = (payload.get("domain") or urlparse(job.offender_uri).netloc).lower()
    if domain != MINNESOTA_DOMAIN:
        return

    page_url = payload.get("final_url") or job.offender_uri
    payload["minnesota_profile"] = parse_minnesota_profile_html(html, page_url=page_url)


def child_text(element: ElementTree.Element, tag: str) -> str | None:
    child = element.find(tag)
    if child is None or child.text is None:
        return None

    text = child.text.strip()
    return text or None


def children_as_dicts(
    element: ElementTree.Element,
    parent_tag: str,
    child_tag: str,
) -> list[dict[str, Any]]:
    parent = element.find(parent_tag)
    if parent is None:
        return []

    rows = []
    for child in parent.findall(child_tag):
        row = {
            grandchild.tag: (grandchild.text or "").strip() or None
            for grandchild in list(child)
        }
        if row:
            rows.append(row)

    return rows


def parse_texas_rapsheet_xml(xml_text: str) -> dict[str, Any]:
    root = ElementTree.fromstring(xml_text)
    if root.tag != "INDV":
        raise ValueError(f"Unexpected Texas rapsheet XML root: {root.tag}")

    return {
        "sid": child_text(root, "DPS_NBR"),
        "risk_code": child_text(root, "RSK_COD"),
        "risk_level": child_text(root, "RSK_COD_LIT"),
        "registration_end": child_text(root, "ERT_COD_LIT") or child_text(root, "ERD_DTE_formatted"),
        "verification_requirement": child_text(root, "VRP_COD_LIT"),
        "sex": child_text(root, "SEX_COD_LIT"),
        "race": child_text(root, "RAC_COD_LIT"),
        "ethnicity": child_text(root, "ETH_COD_LIT"),
        "height": child_text(root, "HGT_QTY_formatted"),
        "weight_lbs": child_text(root, "WGT_QTY"),
        "hair_color": child_text(root, "HAI_COD_LIT"),
        "eye_color": child_text(root, "EYE_COD_LIT"),
        "shoe_size": child_text(root, "SSZ_COD_formatted"),
        "shoe_width": child_text(root, "SWD_COD_formatted"),
        "individual_id": child_text(root, "IND_IDN"),
        "missing_verification_message": child_text(root, "MissingVerificationMessage"),
        "names": children_as_dicts(root, "Names", "Name"),
        "birthdates": children_as_dicts(root, "Birthdates", "Birthdate"),
        "registration_events": children_as_dicts(root, "RegistrationEvents", "RegistrationEvent"),
        "addresses": children_as_dicts(root, "Addresses", "Address"),
        "offenses": children_as_dicts(root, "Offenses", "Offense"),
        "photos": children_as_dicts(root, "Photos", "Photo"),
        "notices": [
            (notice.text or "").strip()
            for notice in root.findall("./Notices/Notice")
            if (notice.text or "").strip()
        ],
    }


def texas_sid_from_url(url: str) -> str | None:
    parsed = urlparse(url)
    if parsed.netloc.lower() != TEXAS_DOMAIN:
        return None

    sid_values = parse_qs(parsed.query).get("sid")
    if not sid_values:
        return None

    sid = sid_values[0].strip()
    return sid or None


def texas_xml_url_from_profile_url(profile_url: str, sid: str) -> str:
    parsed = urlparse(profile_url)
    return urljoin(
        f"{parsed.scheme}://{parsed.netloc}",
        f"/Search/Rapsheet/GetRapsheetXml?{urlencode({'sid': sid})}",
    )


def enrich_texas_payload(
    session: requests.Session,
    *,
    job: OffenderDetailJob,
    response: requests.Response,
    payload: dict[str, Any],
    connect_timeout_seconds: float,
    timeout_seconds: float,
    max_retries: int,
    throttle: RequestThrottle,
) -> None:
    sid = texas_sid_from_url(job.offender_uri) or texas_sid_from_url(response.url)
    if sid is None:
        return

    xml_url = texas_xml_url_from_profile_url(response.url, sid)
    xml_response: requests.Response | None = None
    texas_rapsheet: dict[str, Any] | None = None

    for attempt in range(max_retries + 1):
        xml_response = fetch_url(
            session,
            url=xml_url,
            connect_timeout_seconds=connect_timeout_seconds,
            timeout_seconds=timeout_seconds,
            max_retries=0,
            throttle=throttle,
            log_label=f"Texas rapsheet offender_id={job.id}",
        )

        if len(xml_response.content) > MAX_XML_BYTES:
            raise ValueError(
                f"Texas rapsheet XML too large: {len(xml_response.content)} bytes "
                f"(max {MAX_XML_BYTES})"
            )

        try:
            xml_text = xml_response.text.strip()
            if not xml_text:
                raise ValueError("Texas rapsheet XML response was empty")
            texas_rapsheet = parse_texas_rapsheet_xml(xml_text)
            break
        except (ValueError, ElementTree.ParseError) as exc:
            if attempt >= max_retries:
                raise

            sleep_seconds = min(2**attempt, 30)
            logging.warning(
                "Texas rapsheet offender_id=%s returned invalid XML: %s. Retry in %ss.",
                job.id,
                exc,
                sleep_seconds,
            )
            time.sleep(sleep_seconds)

    if xml_response is None or texas_rapsheet is None:
        raise RuntimeError("unreachable Texas rapsheet retry state")
    if not texas_rapsheet.get("offenses"):
        raise ValueError("Texas rapsheet did not include required offenses")

    texas_rapsheet["source_url"] = xml_response.url
    texas_rapsheet["content_type"] = xml_response.headers.get("Content-Type")
    texas_rapsheet["content_length"] = len(xml_response.content)
    payload["texas_rapsheet"] = texas_rapsheet


def is_conditions_of_use_response(response: requests.Response, html: str) -> bool:
    parsed_url = urlparse(response.url)
    path = parsed_url.path.lower().rstrip("/")
    if path.endswith("/conditionsofuse"):
        return True

    html_head = html[:200_000].lower()
    return (
        "conditions of use" in html_head
        and "g-recaptcha" in html_head
        and "captcharesponse" in html_head
    )


def looks_like_captcha_response(response: requests.Response, html: str) -> bool:
    html_head = html[:200_000].lower()
    return (
        is_cloudflare_challenge(response)
        or "g-recaptcha" in html_head
        or "hcaptcha" in html_head
        or "captcharesponse" in html_head
        or "cf-turnstile" in html_head
        or "recaptcha/api.js" in html_head
        or "data-sitekey" in html_head
    )


def classify_probe_response(response: requests.Response, html: str) -> str:
    if response.status_code == 403 and is_cloudflare_challenge(response):
        return "cloudflare"
    if is_conditions_of_use_response(response, html):
        return CONDITIONS_OF_USE_STATUS
    if looks_like_captcha_response(response, html):
        return "captcha"
    if response.status_code >= 400:
        return f"http_{response.status_code}"
    if len(response.content) > MAX_HTML_BYTES:
        return "too_large"
    return "open_profile"


def run_probe_only(
    conn: psycopg.Connection[dict[str, Any]],
    *,
    args: argparse.Namespace,
    limit: int,
    included_domains: list[str],
    excluded_domains: list[str],
) -> None:
    if args.sample_per_domain < 1:
        raise SystemExit("--sample-per-domain must be greater than zero")

    jobs = fetch_probe_jobs(
        conn,
        limit=limit,
        sample_per_domain=args.sample_per_domain,
        included_domains=included_domains,
        excluded_domains=excluded_domains,
    )

    logging.info(
        (
            "Starting probe-only offender detail check. Loaded=%s sample_per_domain=%s "
            "delay=%ss connect_timeout=%ss read_timeout=%ss included_domains=%s "
            "excluded_domains=%s. No database writes will be performed."
        ),
        len(jobs),
        args.sample_per_domain,
        args.delay_seconds,
        args.connect_timeout_seconds,
        args.timeout_seconds,
        included_domains,
        excluded_domains,
    )

    if not jobs:
        logging.info("No offender detail pages found for probe.")
        return

    headers = parse_headers(args.header)
    summary: dict[tuple[str, str, str], int] = {}

    with requests.Session() as session:
        session.headers.update(headers)
        throttle = RequestThrottle(delay_seconds=args.delay_seconds)

        for index, job in enumerate(jobs, start=1):
            source_domain = urlparse(job.offender_uri).netloc or "unknown"
            logging.info(
                "[probe-only] Processing %s/%s jurisdiction=%s domain=%s offender_id=%s url=%s",
                index,
                len(jobs),
                job.jurisdiction_id,
                source_domain,
                job.id,
                job.offender_uri,
            )

            try:
                response = probe_detail_page(
                    session,
                    job=job,
                    connect_timeout_seconds=args.connect_timeout_seconds,
                    timeout_seconds=args.timeout_seconds,
                    max_retries=args.max_retries,
                    throttle=throttle,
                )
                html = response.text
                result = classify_probe_response(response, html)
                final_domain = urlparse(response.url).netloc or source_domain
                parser = DetailMetadataParser()
                parser.feed(html[:200_000])
                logging.info(
                    (
                        "[probe-only] result jurisdiction=%s source_domain=%s final_domain=%s "
                        "offender_id=%s result=%s http_status=%s title=%s final_url=%s"
                    ),
                    job.jurisdiction_id,
                    source_domain,
                    final_domain,
                    job.id,
                    result,
                    response.status_code,
                    parser.title,
                    response.url,
                )
            except requests.RequestException as exc:
                result = "request_error"
                logging.warning(
                    "[probe-only] result jurisdiction=%s domain=%s offender_id=%s result=%s error=%s",
                    job.jurisdiction_id,
                    source_domain,
                    job.id,
                    result,
                    exc,
                )

            key = (job.jurisdiction_id or "unknown", source_domain, result)
            summary[key] = summary.get(key, 0) + 1

    logging.info("[probe-only] summary")
    for (jurisdiction_id, domain, result), count in sorted(summary.items()):
        logging.info(
            "[probe-only] summary jurisdiction=%s domain=%s result=%s count=%s",
            jurisdiction_id,
            domain,
            result,
            count,
        )


def update_profile_payload(
    conn: psycopg.Connection[dict[str, Any]],
    *,
    offender_id: int,
    payload_update: dict[str, Any],
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            update api.offeders
            set profile_payload = profile_payload || %s::jsonb
            where id = %s
            """,
            (Jsonb(payload_update), offender_id),
        )
    conn.commit()


def run_parse_stored(
    conn: psycopg.Connection[dict[str, Any]],
    *,
    args: argparse.Namespace,
    limit: int,
    included_domains: list[str],
    excluded_domains: list[str],
) -> None:
    jobs = fetch_stored_parse_jobs(
        conn,
        limit=limit,
        reparse_stored=args.reparse_stored,
        included_domains=included_domains,
        excluded_domains=excluded_domains,
    )

    logging.info(
        (
            "Starting stored profile parse. Loaded=%s reparse_stored=%s dry_run=%s "
            "included_domains=%s excluded_domains=%s."
        ),
        len(jobs),
        args.reparse_stored,
        args.dry_run,
        included_domains,
        excluded_domains,
    )

    if not jobs:
        logging.info("No stored profiles found for parsing.")
        return

    parsed_count = 0
    failed_count = 0

    for index, job in enumerate(jobs, start=1):
        page_url = job.profile_payload.get("final_url") or job.offender_uri
        try:
            minnesota_profile = parse_minnesota_profile_html(
                job.profile_raw_html,
                page_url=page_url,
            )
            parsed_count += 1

            logging.info(
                (
                    "Parsed stored profile %s/%s offender_id=%s jurisdiction=%s "
                    "fields=%s name=%s"
                ),
                index,
                len(jobs),
                job.id,
                job.jurisdiction_id,
                len(minnesota_profile.get("fields", {})),
                minnesota_profile.get("full_name"),
            )

            if args.dry_run:
                continue

            update_profile_payload(
                conn,
                offender_id=job.id,
                payload_update={"minnesota_profile": minnesota_profile},
            )
        except ValueError as exc:
            failed_count += 1
            logging.warning(
                "Failed parsing stored profile offender_id=%s url=%s error=%s",
                job.id,
                job.offender_uri,
                exc,
            )
            if not args.dry_run:
                mark_failed(conn, offender_id=job.id, error=str(exc))

    logging.info(
        "Stored profile parse finished. parsed=%s failed=%s dry_run=%s.",
        parsed_count,
        failed_count,
        args.dry_run,
    )


def mark_fetched(
    conn: psycopg.Connection[dict[str, Any]],
    *,
    offender_id: int,
    payload: dict[str, Any],
    html: str,
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            update api.offeders
            set
                profile_payload = %s::jsonb,
                profile_raw_html = %s,
                profile_fetched_at = now(),
                profile_fetch_status = 'fetched',
                profile_fetch_error = null
            where id = %s
            """,
            (Jsonb(payload), html, offender_id),
        )
    conn.commit()


def mark_conditions_of_use(
    conn: psycopg.Connection[dict[str, Any]],
    *,
    offender_id: int,
    payload: dict[str, Any],
    html: str,
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            update api.offeders
            set
                profile_payload = %s::jsonb,
                profile_raw_html = %s,
                profile_fetched_at = null,
                profile_fetch_status = %s,
                profile_fetch_error = 'Redirected to ConditionsOfUse/reCAPTCHA instead of offender detail page.'
            where id = %s
            """,
            (Jsonb(payload), html, CONDITIONS_OF_USE_STATUS, offender_id),
        )
    conn.commit()


def mark_failed(
    conn: psycopg.Connection[dict[str, Any]],
    *,
    offender_id: int,
    error: str,
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            update api.offeders
            set
                profile_fetched_at = case
                    when jsonb_array_length(
                        coalesce(profile_payload #> '{texas_rapsheet,offenses}', '[]'::jsonb)
                    ) > 0
                        then profile_fetched_at
                    else now()
                end,
                profile_fetch_status = case
                    when jsonb_array_length(
                        coalesce(profile_payload #> '{texas_rapsheet,offenses}', '[]'::jsonb)
                    ) > 0
                        then profile_fetch_status
                    else 'failed'
                end,
                profile_fetch_error = case
                    when jsonb_array_length(
                        coalesce(profile_payload #> '{texas_rapsheet,offenses}', '[]'::jsonb)
                    ) > 0
                        then null
                    else %s
                end
            where id = %s
            """,
            (error[:2000], offender_id),
        )
    conn.commit()


def run() -> None:
    args = parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    if not args.all and args.limit < 1:
        raise SystemExit("--limit must be greater than zero")

    limit = 2_147_483_647 if args.all else args.limit

    with psycopg.connect(args.database_url, row_factory=dict_row) as conn:
        included_domains = [
            domain.strip()
            for domain in args.include_domain
            if domain.strip()
        ]
        excluded_domains = [
            domain.strip()
            for domain in args.exclude_domain
            if domain.strip()
        ]

        if args.probe_only:
            run_probe_only(
                conn,
                args=args,
                limit=limit,
                included_domains=included_domains,
                excluded_domains=excluded_domains,
            )
            return

        ensure_profile_columns(conn)

        if args.parse_stored:
            run_parse_stored(
                conn,
                args=args,
                limit=limit,
                included_domains=included_domains,
                excluded_domains=excluded_domains,
            )
            return

        jobs = fetch_pending_jobs(
            conn,
            limit=limit,
            retry_failed=args.retry_failed,
            include_fetched=args.include_fetched,
            included_domains=included_domains,
            excluded_domains=excluded_domains,
        )

        logging.info(
            (
                "Starting offender detail ETL. Loaded=%s delay=%ss connect_timeout=%ss "
                "read_timeout=%ss retry_failed=%s include_fetched=%s dry_run=%s "
                "included_domains=%s excluded_domains=%s."
            ),
            len(jobs),
            args.delay_seconds,
            args.connect_timeout_seconds,
            args.timeout_seconds,
            args.retry_failed,
            args.include_fetched,
            args.dry_run,
            included_domains,
            excluded_domains,
        )

        if not jobs:
            logging.info("No pending offender detail pages found.")
            return

        headers = parse_headers(args.header)

        with requests.Session() as session:
            session.headers.update(headers)
            throttle = RequestThrottle(delay_seconds=args.delay_seconds)
            domain_failures: dict[str, int] = {}

            for index, job in enumerate(jobs, start=1):
                domain = urlparse(job.offender_uri).netloc
                if (
                    args.domain_failure_threshold > 0
                    and domain_failures.get(domain, 0) >= args.domain_failure_threshold
                ):
                    logging.warning(
                        (
                            "Skipping offender detail %s/%s offender_id=%s domain=%s "
                            "because the domain already failed %s time(s) in this run."
                        ),
                        index,
                        len(jobs),
                        job.id,
                        domain,
                        domain_failures[domain],
                    )
                    continue

                logging.info(
                    "Processing offender detail %s/%s offender_id=%s name=%s url=%s",
                    index,
                    len(jobs),
                    job.id,
                    job.full_name,
                    job.offender_uri,
                )

                if args.dry_run:
                    logging.info("[dry-run] would fetch offender_id=%s url=%s", job.id, job.offender_uri)
                    continue

                try:
                    response = fetch_detail_page(
                        session,
                        job=job,
                        connect_timeout_seconds=args.connect_timeout_seconds,
                        timeout_seconds=args.timeout_seconds,
                        max_retries=args.max_retries,
                        throttle=throttle,
                    )
                    if len(response.content) > MAX_HTML_BYTES:
                        raise ValueError(
                            f"Detail page too large: {len(response.content)} bytes "
                            f"(max {MAX_HTML_BYTES})"
                        )

                    html = response.text
                    payload = build_profile_payload(job=job, response=response, html=html)
                    if is_conditions_of_use_response(response, html):
                        logging.warning(
                            (
                                "Offender detail offender_id=%s redirected to ConditionsOfUse. "
                                "Marking status=%s."
                            ),
                            job.id,
                            CONDITIONS_OF_USE_STATUS,
                        )
                        mark_conditions_of_use(
                            conn,
                            offender_id=job.id,
                            payload=payload,
                            html=html,
                        )
                        continue

                    enrich_parsed_profile_payload(job=job, payload=payload, html=html)
                    enrich_texas_payload(
                        session,
                        job=job,
                        response=response,
                        payload=payload,
                        connect_timeout_seconds=args.connect_timeout_seconds,
                        timeout_seconds=args.timeout_seconds,
                        max_retries=args.max_retries,
                        throttle=throttle,
                    )
                    mark_fetched(conn, offender_id=job.id, payload=payload, html=html)

                except (requests.RequestException, ValueError, ElementTree.ParseError) as exc:
                    domain_failures[domain] = domain_failures.get(domain, 0) + 1
                    logging.warning(
                        "Failed offender detail offender_id=%s url=%s error=%s",
                        job.id,
                        job.offender_uri,
                        exc,
                    )
                    mark_failed(conn, offender_id=job.id, error=str(exc))


if __name__ == "__main__":
    run()
