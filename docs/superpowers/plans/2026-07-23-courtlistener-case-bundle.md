# CourtListener Case Bundle Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add one batch command that enriches each selected case with defendants, attorneys, documents, related districts/plaintiffs, and party classification.

**Architecture:** Reuse the existing enrichment functions and add `case_id` filters where missing. A bundle selector chooses cases with any pending enrichment, then calls the existing single-purpose enrichers for each case.

**Tech Stack:** Python, psycopg, CourtListener API, pytest.

---

### Task 1: Bundle Selection Helpers

**Files:**
- Modify: `tests/test_courtlistener_cases.py`
- Modify: `app/etl/courtlistener_cases.py`

- [ ] Add tests for related-district candidate detection.
- [ ] Implement `case_looks_like_related_district_candidate`.
- [ ] Run targeted tests.

### Task 2: Case-Scoped Existing Enrichers

**Files:**
- Modify: `app/etl/courtlistener_cases.py`

- [ ] Add optional `case_id` to defendant and related-district DB enrichers.
- [ ] Reuse existing `case_id` arguments on attorneys/documents.
- [ ] Run tests.

### Task 3: Bundle Command

**Files:**
- Modify: `app/etl/courtlistener_cases.py`
- Modify: `tests/test_courtlistener_cases.py`

- [ ] Add `enrich_existing_case_bundle_in_db`.
- [ ] Add CLI flag `--enrich-case-bundle`.
- [ ] Run tests and a small local proof with `--enrich-limit 1`.
