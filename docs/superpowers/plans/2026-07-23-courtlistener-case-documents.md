# CourtListener Case Documents Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Store important CourtListener docket documents for hotel trafficking cases, especially complaint PDFs and Rule 30(b)(6) documents.

**Architecture:** Reuse the existing CourtListener docket-entries API helper pattern. Add a child table for document hits, parser helpers that classify docket entries/RECAP documents, and a batch enrichment CLI that stores free PDF URLs or purchase-required markers.

**Tech Stack:** Python, requests, psycopg, PostgreSQL, pytest.

---

### Task 1: Document Parser Helpers

**Files:**
- Modify: `tests/test_courtlistener_cases.py`
- Modify: `app/etl/courtlistener_cases.py`

- [ ] Add failing tests for complaint PDF extraction and purchase-required complaint detection.
- [ ] Implement `extract_case_document_records_from_entry` and URL/status helpers.
- [ ] Run `pytest tests/test_courtlistener_cases.py`.

### Task 2: Schema and View

**Files:**
- Modify: `tests/test_hotel_trafficking_schema.py`
- Modify: `database/schema.sql`

- [ ] Add failing schema test for `api.hotel_trafficking_case_documents` and `api.hotel_trafficking_case_document_view`.
- [ ] Add table and DBeaver-friendly view.
- [ ] Run schema tests.

### Task 3: DB Enrichment Command

**Files:**
- Modify: `app/etl/courtlistener_cases.py`
- Modify: `tests/test_courtlistener_cases.py`

- [ ] Add batch function `enrich_existing_case_documents_in_db`.
- [ ] Add CLI flag `--enrich-case-documents` and optional `--enrich-case-id` reuse.
- [ ] Apply DB DDL locally and run a one-case proof.
