# Multi-Marketplace ERP & AI E-Invoicing Engine

[![CI — Lint, Test & AI Eval](https://github.com/Hayrismsek-dot/ecommerce-erp-ai-invoicing/actions/workflows/ci.yml/badge.svg)](https://github.com/Hayrismsek-dot/ecommerce-erp-ai-invoicing/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16-336791)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ED)

Production-grade **E-Commerce ERP & Automated E-Invoicing Engine** built with **FastAPI, PostgreSQL (SQLAlchemy 2.0), Pydantic v2, and Deterministic AI Guardrails**. Designed to aggregate orders from Turkish marketplaces (**Hepsiburada, N11, Idefix**), validate financial/VAT integrity, and safely issue e-invoices through the **Logo İşbaşı ERP API** with strict idempotency.

---

## System Architecture

```text
[Marketplaces: Hepsiburada / N11 / Idefix]
                   │
                   ▼
      [FastAPI Ingestion & Dashboard]
                   │
                   ▼
  ┌────────────────────────────────────────┐
  │   AI Audit & Deterministic Guardrails  │
  │  • Strict Pydantic v2 Structured Output│
  │  • Confidence & Anomaly Thresholds     │
  │  • Rule-Based Fallback (Zero-Trust AI) │
  │  • Decimal Gross-to-Net/VAT Split      │
  │  • 0.02 TRY Reconciliation Tolerance   │
  └────────────────┬───────────────────────┘
                   │
          (SHA-256 Idempotency)
                   ▼
  [PostgreSQL 16] ◄──► [Logo İşbaşı ERP API]
```

## Key Engineering Decisions

* **Zero-Trust AI Guardrails (`app/services/ai_guardrails.py`):** LLM outputs are constrained by strict Pydantic v2 schemas (`AIOrderAuditResult`). Any classification with `confidence_score < 0.85`, an `anomaly_detected` flag, or a human-review flag automatically falls back to deterministic business rules.
* **Financial Precision (`Decimal` & `Numeric(12, 2)`):** All monetary calculations use fixed-point `Decimal` arithmetic (`ROUND_HALF_UP`) and PostgreSQL `NUMERIC(12, 2)` columns to eliminate floating-point rounding drift.
* **Idempotent E-Invoicing (`app/services/invoice_orchestrator.py`):** Every order generates a deterministic SHA-256 `idempotency_key` (`MARKETPLACE:EXTERNAL_ORDER_ID`), preventing duplicate tax invoices during network retries or webhook replays.
* **Continuous Quality & Evals (`.github/workflows/ci.yml`):** Every push triggers Ruff linting, Pytest integration/mock suites (`respx` for Logo İşbaşı API), and a 15-scenario financial guardrail evaluation (`eval/run_eval.py`) against a live PostgreSQL 16 container.

---

## Project Structure

```text
ecommerce-erp-ai-invoicing/
├── .github/workflows/ci.yml        # GitHub Actions CI/CD (Ruff + Pytest + Evals)
├── app/
│   ├── core/config.py              # Pydantic v2 Settings management
│   ├── db/
│   │   ├── database.py             # SQLAlchemy 2.0 Engine & Session
│   │   └── models.py               # Order, OrderItem, Invoice relational models
│   ├── schemas/order.py            # Strict API Request/Response schemas
│   ├── services/
│   │   ├── ai_guardrails.py        # Structured Outputs & Deterministic Validator
│   │   └── invoice_orchestrator.py # Idempotent Logo İşbaşı API orchestration
│   └── main.py                     # FastAPI entry point & bilingual dashboard route
├── eval/
│   ├── dataset.json                # 15 real-world VAT, anomaly & mismatch scenarios
│   └── run_eval.py                 # Automated guardrail accuracy evaluator
├── tests/                          # Pytest unit, API & httpx/respx mock tests
├── docker-compose.yml              # FastAPI + PostgreSQL 16 one-command stack
├── Dockerfile
└── index.html                      # Bilingual ERP Operations Dashboard
```

---

## Quick Start (Docker Compose)

```bash
cp .env.example .env
docker compose up --build -d
```

* **Operations Dashboard:** `http://localhost:8000/`
* **Swagger / OpenAPI Docs:** `http://localhost:8000/docs`
* **Health Check:** `http://localhost:8000/health`

## Local Testing, Linting & AI Evals

```bash
pip install -r requirements.txt
ruff check app tests eval
pytest -v
python eval/run_eval.py
```
