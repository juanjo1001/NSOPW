from pathlib import Path


def test_hotel_trafficking_tables_are_declared() -> None:
    schema_sql = Path("database/schema.sql").read_text()

    assert "create table if not exists api.hotel_trafficking_cases" in schema_sql
    assert "courtlistener_docket_id bigint not null unique" in schema_sql
    assert "district text" in schema_sql
    assert "district_code text" in schema_sql
    assert "party_case_type text not null default 'person_vs_entity'" in schema_sql
    assert "check (party_case_type in ('person_vs_entity', 'person_vs_person', 'entity_vs_entity', 'entity_vs_person'))" in schema_sql
    assert "source_payload jsonb not null default '{}'::jsonb" in schema_sql

    assert "create table if not exists api.hotel_trafficking_defendants" in schema_sql
    assert "case_id bigint not null references api.hotel_trafficking_cases" in schema_sql
    assert "is_hotel_defendant boolean not null default false" in schema_sql

    assert "create table if not exists api.hotel_trafficking_case_matches" in schema_sql
    assert "matched_code_section text" in schema_sql
    assert "query_used text" in schema_sql

    assert "create table if not exists api.hotel_trafficking_defendant_groups" in schema_sql
    assert "canonical_name text not null unique" in schema_sql

    assert "create table if not exists api.hotel_trafficking_defendant_aliases" in schema_sql
    assert "suggested_canonical_name text not null" in schema_sql
    assert "normalized_name text not null" in schema_sql


def test_hotel_trafficking_case_attorney_view_is_declared() -> None:
    schema_sql = Path("database/schema.sql").read_text()

    assert "create or replace view api.hotel_trafficking_case_attorney_view as" in schema_sql
    assert "c.id as case_id" in schema_sql
    assert "c.case_name" in schema_sql
    assert "d.name as defendant" in schema_sql
    assert "a.attorney_name" in schema_sql
    assert "nullif(split_part(a.contact_raw, E'\\n', 1), '') as law_firm" in schema_sql
    assert "a.contact_raw as full_contact" in schema_sql


def test_hotel_trafficking_case_documents_are_declared() -> None:
    schema_sql = Path("database/schema.sql").read_text()

    assert "create table if not exists api.hotel_trafficking_case_documents" in schema_sql
    assert "document_type text not null" in schema_sql
    assert "check (document_type in ('complaint', 'rule_30_b_6'))" in schema_sql
    assert "pdf_url text" in schema_sql
    assert "is_purchase_required boolean not null default false" in schema_sql
    assert "create or replace view api.hotel_trafficking_case_document_view as" in schema_sql
    assert "doc.document_type" in schema_sql
    assert "doc.pdf_url" in schema_sql


def test_courtlistener_enrichment_jobs_are_declared() -> None:
    schema_sql = Path("database/schema.sql").read_text()

    assert "create table if not exists api.courtlistener_enrichment_jobs" in schema_sql
    assert "job_type text not null" in schema_sql
    assert "check (job_type in ('defendants', 'attorneys', 'documents', 'related_districts', 'party_case_type'))" in schema_sql
    assert "status text not null default 'pending'" in schema_sql
    assert "run_after timestamptz not null default now()" in schema_sql
    assert "unique (case_id, job_type)" in schema_sql


def test_courtlistener_search_jobs_are_declared() -> None:
    schema_sql = Path("database/schema.sql").read_text()

    assert "create table if not exists api.courtlistener_search_jobs" in schema_sql
    assert "query text not null" in schema_sql
    assert "result_type text not null default 'r'" in schema_sql
    assert "next_url text" in schema_sql
    assert "completed boolean not null default false" in schema_sql
    assert "unique (query, result_type)" in schema_sql


def test_courtlistener_schema_excludes_nsopw_tables() -> None:
    schema_sql = Path("database/courtlistener_schema.sql").read_text()

    assert "create table if not exists api.hotel_trafficking_cases" in schema_sql
    assert "create table if not exists api.courtlistener_search_jobs" in schema_sql
    assert "create table if not exists api.courtlistener_enrichment_jobs" in schema_sql
    assert "api.offeders" not in schema_sql
    assert "api.zipcodes" not in schema_sql
    assert "api.nsopw_zip_etl_progress" not in schema_sql
