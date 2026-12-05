# Multi-Marketplace ERP & AI E-Invoicing Engine

A production-grade **Backend & Applied AI Automation** system built with **FastAPI**, **SQLite (WAL Mode)**, **httpx**, and **Google GenAI SDK**. Automates multi-channel e-commerce order ingestion (Hepsiburada OMS REST, N11 SOAP/XML, Trendyol Webhooks), Turkish Revenue Administration (GİB) e-invoice generation via **Logo İşbaşı ERP**, automated ETTN PDF retrieval, and AI-powered error diagnostics.

## Key Engineering Highlights

1. **Multi-Protocol Marketplace Adapters:**
   - **Hepsiburada OMS:** Paginated sliding-window order & package scanning (`_hb_scan`) with automatic line-item enrichment.
   - **N11 SOAP/XML:** Namespace-aware XML request/response parser for delivered order extraction.
   - **Webhook Ingestion:** Token-authenticated REST endpoint (`/api/orders/ingest`) with Turkish city/district normalization.
2. **Logo İşbaşı ERP & E-Archive Automation:**
   - Multi-endpoint invoice reconciliation (`GetOutgoingInvoiceDataList`) matching manual ERP invoices against pending marketplace orders by order number or amount tolerance.
   - Automated Base64 ETTN PDF fetching (`DocumentDatawithuuid`) and structured customer directory archiving.
   - Cash-flow & marketplace payout scheduling engine (`/api/reports/analytics`).
3. **Gemini AI Reconciliation & Error Auditor (`/api/ai/reconcile-and-audit`):**
   - Uses **Gemini 3.5 Flash** with Pydantic **Structured Outputs** to diagnose GİB tax ID validation errors, address anomalies, and unbilled orders with bilingual (EN/TR) remediation steps.

## Quickstart

```bash
pip install -r requirements.txt
cp .env.example .env
uvicorn main:app --reload --port 8000