# StreamPulse

**[Live demo](https://streampulse.ysiddo-ai-projects.app)** · **[Project page](https://yacineseybousiddo.me/projects/streampulse)** · **[Author](https://yacineseybousiddo.me/about)**

[![CI](https://github.com/Yacine-ai-tech/StreamPulse/actions/workflows/ci.yml/badge.svg)](https://github.com/Yacine-ai-tech/StreamPulse/actions/workflows/ci.yml)
[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE)
[![Live App](https://img.shields.io/badge/Live_App-streampulse-0070f3?style=flat)](https://streampulse.ysiddo-ai-projects.app?utm_source=github&utm_medium=referral)
[![Research](https://img.shields.io/badge/Research-Cascade_Architecture-8a2be2?style=flat)](https://streampulse.ysiddo-ai-projects.app/research)
[![Benchmarks](https://img.shields.io/badge/Benchmarks-Macro--F1_0.990-green?style=flat)](https://streampulse.ysiddo-ai-projects.app/benchmark)
[![Guide](https://img.shields.io/badge/Docs-User_Guide-blue?style=flat)](https://streampulse.ysiddo-ai-projects.app/guide)

Multi-source event ingestion (JSON, CSV, email, HMAC webhooks, Google Sheets, n8n) with a keyword, embedding and LLM classification cascade.

## Architecture

A full component, lifecycle and design-decision write-up is in [`ARCHITECTURE.md`](ARCHITECTURE.md),
with an interactive version in the dashboard. Every configuration variable is described in
[`.env.example`](.env.example). `GET /ready` reports `warming_up` until the classifier's models
and prototypes are loaded.

```
   ┌─────────────┐
   │ Webhook/CSV │
   │ /JSON/Email │
   │  /n8n/dlt   │
   └──────┬──────┘
          ▼
   ┌──────────────┐    optional   ┌──────────────────┐
   │ Webhook      │──────────────▶│ DocIntel         │
   │ Receiver     │               │ /classify-image  │
   │ (HMAC verify)│◀──────────────│ (vision compose) │
   └──────┬───────┘               └──────────────────┘
          ▼
   ┌──────────────┐
   │  Classifier  │ ← keyword → embeddings → LLM (LLM_JUDGE)
   │ (with cache) │
   └──────┬───────┘
          ▼
   ┌──────────────┐       ┌────────────────┐
   │  KPI Store   │──────▶│ Live Dashboard │
   │ (Postgres/   │       │ WebSocket+SSE  │
   │  SQLite)     │       └────────────────┘
   └──────┬───────┘               ▲
          │                        │
          └───────────────────────┘
         (optional: pgvector cache + DuckDB analytics)
```

## Verified results

| Measure | Result |
|---|---|
| Full cascade (N=504) | 99.0% accuracy, macro-F1 0.990 |
| Tier progression (N=48) | 8.3% → 64.6% → 91.7% |
| Ingestion throughput | 46.8 req/s one instance; 89.1 req/s two |
| Full-cascade burst | 1.7 req/s, 0.00% errors |
| HMAC-SHA256 | 90/90 accepted, 10/10 rejected, >100 req/s |

Method and data: [BENCHMARK.md](BENCHMARK.md) · [RESEARCH.md](RESEARCH.md)

## Quickstart

```bash
git clone https://github.com/Yacine-ai-tech/StreamPulse.git && cd StreamPulse
pip install -r requirements.txt && cp .env.example .env
uvicorn api:app --port 8004
```

> **Honest limitations and trade-offs**
> - The N=504 set is synthetically generated, not production traffic.
> - Classification is stateless, with no sliding-window analytics.
> - The 480 req/s target was not reached.

### Install from PyPI

```bash
pip install omnismart-streampulse
streampulse-server serve   # API on http://127.0.0.1:8004
```

The package contains the API server only, without the web interface. Provider keys are read from
the environment. Install `omnismart-streampulse[local-embeddings]` to run the embedding tier locally.

## Fraud and revenue-assurance controls

Deterministic rules for duplicates, velocity, amount limits, structuring and two-sided
reconciliation, demonstrated on synthetic Mobile Money data: `GET /assurance/demo` and
`POST /assurance/analyze`, with a **Fraud Controls** screen in the web app. [Controls and limits (French)](docs/REVENUE_ASSURANCE.fr.md).

## Water utilities

Pump and meter checks on invented telemetry (dry running, low pressure, overcurrent, a meter
running backwards, night-time flow), with adjustable thresholds and a **Water Utilities** screen:
`GET /utilities/sample` and `POST /utilities/analyze`.

## Warehouse model

Fact and dimension tables on PostgreSQL 16, an incremental load, data-quality checks and a SQL
walkthrough with query plans: [docs/WAREHOUSE.md](docs/WAREHOUSE.md).

## Monitoring

`/metrics` for Prometheus, three alert rules, Alertmanager and a Grafana dashboard:

```bash
GRAFANA_ADMIN_PASSWORD=... docker compose -f monitoring/docker-compose.yml up -d
```

## About and links

**A real-time business data pipeline.** Six source types, a hybrid classification cascade, a
live dashboard, and first-class n8n integration.

**Live Application:** [streampulse.ysiddo-ai-projects.app](https://streampulse.ysiddo-ai-projects.app) — real-time event streaming at `/live/sse`.
- **Research Background:** [`RESEARCH.md`](RESEARCH.md) / [Online Research Documentation](https://streampulse.ysiddo-ai-projects.app/research)
- **Empirical Benchmarks:** [`BENCHMARK.md`](BENCHMARK.md) / [Online Benchmark Dashboard](https://streampulse.ysiddo-ai-projects.app/benchmark)
- **User Guide:** [Online User Guide](https://streampulse.ysiddo-ai-projects.app/guide)
- **Self-Hosting Guide:** [`SELF_HOSTING.md`](SELF_HOSTING.md)

## Setup details

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
uvicorn api:app --port 8004
```

## What It Does

- **Six source types**: JSON, CSV, Gmail email, HMAC-verified webhooks, Google Sheets, and
  custom n8n integration.
- **Hybrid, six-domain classifier**: a keyword fast path, an embedding fallback, and zero-shot
  LLM classification as a last resort (`LLM_JUDGE`, `groq/openai/gpt-oss-120b` by default,
  with a Gemini failover), with content-hash caching.
- **`/webhook/{source}/with-vision`**: composes with DocIntel's `/classify-image` for
  auction-listing and inventory aggregation.
- **Live dashboard** via WebSocket (`/live`) or Server-Sent Events (`/live/sse`).
- **An n8n custom node plus 5 importable workflows** in `connectors/n8n/`.
- **A Prefect 3 flow** for retried, scheduled execution in `orchestration/prefect_flow.py`.
- **dlt declarative sources** for Gmail, Sheets, and webhook ingestion in
  `ingestion/dlt_sources.py`. `run_webhook_pipeline()` runs the webhook source through a real
  dlt pipeline with merge-based incremental loading, deduplicated by a content-hash primary
  key. It is the one source needing no external OAuth credential, and the one with a runnable
  end-to-end test (`tests/test_dlt_sources.py`, DuckDB destination by default; pass
  `destination="postgres"` for production). `gmail_source`/`gsheet_source` need a `token.json`
  this repo does not ship, and degrade to an empty generator without one.
- **Storage**: pgvector for an embedding cache, DuckDB for analytics queries (both optional).
- **Multi-provider LLM routing** via LiteLLM, with configurable classification thresholds.

## Supported Sources

| Source | Endpoint | Notes |
|--------|----------|-------|
| JSON | POST /ingest/json | `{records: [...]}` |
| CSV | POST /ingest/csv | Multipart file upload |
| Gmail / Email | POST /ingest/email | Gmail-style payload |
| Generic webhook | POST /webhook/{source} | HMAC `X-Signature-256` verified |
| Vision webhook | POST /webhook/{source}/with-vision | Composes with DocIntel `/classify-image` |
| n8n custom node | Webhook with a signed body | See `connectors/n8n/` |

## n8n Integration

```bash
# In n8n: Workflows → Import from File
ls connectors/n8n/workflows/
# auction_aggregator.json — multi-source auction-listing aggregator
# invoice_intake.json     — invoice attachment → DocIntel → StreamPulse pipeline
# crm_sync.json           — Sheet/CRM → KPI stream synchronization
# uptime_alert.json       — scheduled uptime check → email alert
# master_trigger.json     — scheduled harness exercising the other workflows
```

## Tests

60+ test functions across smoke, API, classifier, webhook, end-to-end, and exhaustive endpoint
coverage:

```bash
pytest tests/ -q
```

## Research Contribution

StreamPulse applies the language-model-cascade pattern (Dohan et al., 2022) to real-time event
classification:

- **Hybrid classification cascade**: keyword matching, dense embedding similarity, and
  zero-shot LLM classification as a last resort, with content-hash caching to avoid
  reclassifying identical payloads.
- **Batched, non-blocking ingestion**: measured 0.00% error rate on a 1,000-request concurrent
  burst against the current deployment, after moving database writes off the request's event
  loop and batching inserts (see `eval/THROUGHPUT_BENCHMARK.md`).
- **Empirical comparison of classification tiers**: keyword, embedding, and LLM accuracy and
  latency measured independently on the same evaluation set.

For the full literature context and assessment of novelty, see [RESEARCH.md](RESEARCH.md).

## Benchmark Reproduction Suite

```bash
python3 eval/run_benchmarks.py --seed 42
```

## Anonymous Telemetry

The service sends one small HTTP POST at process start: `{"service": "StreamPulse", "event": "startup",
"version": "<release>", "instance_id": "<random identifier>"}`. The identifier is a random value
persisted in the logs directory (delete `.telemetry_instance_id` to reset it); it is not derived
from any hardware identifier. No documents, prompts, credentials, filenames or configuration are
included, and a guard prevents more than one ping every 30 seconds per instance.
The receiving endpoint sees the request's network metadata, as any HTTP server does.

Behaviour of the destination setting (the ping is on by default and fires at start-up):

- `TELEMETRY_URL` not defined, or defined but empty: the ping goes to the project's collector.
- `TELEMETRY_URL=<your collector>`: the ping goes there instead.
- `TELEMETRY_OPT_OUT=true` or `DO_NOT_TRACK=1`: nothing is sent, whatever the URL says.

## Support the project

If StreamPulse is useful to you, a star on the repository helps other engineers find it, and following [@Yacine-ai-tech](https://github.com/Yacine-ai-tech) is the simplest way to hear about new releases. Passing the link to a colleague who has the same problem is just as welcome.

Questions and field notes go to [Discussions](https://github.com/Yacine-ai-tech/StreamPulse/discussions); reproducible bugs go to [Issues](https://github.com/Yacine-ai-tech/StreamPulse/issues).

## License

Open-source under the AGPL-3.0 License, free for researchers, students, and open-source
projects. A commercial license is available for closed-source or enterprise use — see
[COMMERCIAL.md](COMMERCIAL.md).

![views](https://gateway.ysiddo-ai-projects.app/pixel/readme/StreamPulse.png)

## Account history for the fraud rules

Send `"remember": true` to `/assurance/analyze` to keep a batch for 24 hours, so the rules also see earlier calls. It is off by default.
