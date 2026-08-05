# CourtListener Cloud Workers Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the CourtListener ETL runnable in the cloud with automatic search and enrichment workers.

**Architecture:** Add a small Python worker module that wraps the existing `app.etl.courtlistener_cases` CLI functions through subprocess-style argument calls, controlled by environment variables. Add a Dockerfile that can run the FastAPI app or the CourtListener worker with different commands. Keep state JSON as a first cloud-ready step, while DB-backed search jobs can be added later.

**Tech Stack:** Python 3.13, FastAPI, psycopg, requests, Docker, Postgres.

---

### Task 1: Add Cloud Worker Entrypoint

**Files:**
- Create: `app/etl/courtlistener_cloud_worker.py`
- Test: `tests/test_courtlistener_cloud_worker.py`

- [ ] Write tests for env parsing and command argument generation.
- [ ] Implement worker modes: `search_once`, `enrich_once`, `seed_queue`, `loop`.
- [ ] Verify worker does not call CourtListener during unit tests.

### Task 2: Add Docker Packaging

**Files:**
- Create: `Dockerfile`
- Create: `.dockerignore`
- Modify: `requirements.txt`

- [ ] Build image with app and ETL dependencies.
- [ ] Default command starts FastAPI.
- [ ] Worker command can be overridden in cloud provider.

### Task 3: Add Cloud Run Documentation

**Files:**
- Create or modify: `docs/courtlistener-cloud-workers.md`

- [ ] Document required env vars.
- [ ] Document commands for API, search worker, enrichment worker, and seed job.
- [ ] Document recommended schedule and rate-limit behavior.

### Task 4: Verification

**Files:**
- Test: `tests/test_courtlistener_cloud_worker.py`

- [ ] Run targeted tests.
- [ ] Run existing CourtListener tests.
- [ ] Run Docker build if local Docker is available.
