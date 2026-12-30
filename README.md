# Solace Scoop

**Account intelligence for Solace colleagues** — powered by Solace Agent Mesh.

The scheduled digest uses shared public discovery in batches of up to four sampled companies. Topics include stakeholders, integration, IT initiatives, partner activity, recent news and competitive threats. A weekly email digest delivers fresh, sourced signals and suggested next steps.

**[Live demo](https://raphael-solace.github.io/solace-scoop/)**

---

## How it works

1. Colleagues manage their customer accounts through the account page and FastAPI API, backed by RDS
2. EventBridge launches the weekly pipeline in ECS Fargate
3. Weekly discovery uses Gemini Flash through LiteLLM Responses; a small chat model turns the cited evidence into structured signals, with bounded concurrency
4. A three-layer quality gate filters out stale, vague, or repeated signals
5. A Solace-branded email lands in the colleague's inbox with actionable intel

## Architecture

```
Account page / FastAPI / RDS PostgreSQL
    |
    v
[ECS Digest Pipeline - shared public research and per-user history]
    |
    +---> Champions & Stakeholders
    +---> EDA & Integration
    +---> IT Initiatives
    +---> Partner Activity (Accenture, Deloitte...)
    +---> Recent News (last 14 days only)
    +---> Risks & Competitive (Confluent, TIBCO, IBM MQ...)
    |
    v
[Ranking] → [Date Filter] → [Dedup] → [LLM Review]
    |
    v
Solace-branded email digest
```

## Quality gate

Signals pass through three layers before reaching an inbox:

1. **Date filter** — drops signals with dates older than 14 days and background info
2. **History dedup** — checks source URLs, headlines, and event fingerprints against 12 weeks of delivered signals
3. **LLM review** — GPT-4o-mini reviews repeated events through LiteLLM

Weekly readiness also checks account ownership, specific source links, delivery-day freshness, candidate uniqueness, and email rendering.

## Configuration

All tunable parameters live in `backend/config.yaml`:

```yaml
digest:
  companies_per_user: 20
  max_signals_per_email: 24
  news_recency_days: 14
```

## Setup

```bash
cp .env.example .env        # configure a reachable Postgres database and providers
cd backend
pip install -r requirements.txt
python run_migrations.py
python run_digest.py --research-only
python run_digest.py --preflight
```

## Production recovery

Production commands run in the ECS digest task with its Secrets Manager configuration and private RDS networking. `--research-only` resumes missing or invalid candidates and keeps ready candidates. A database advisory lock serializes scheduled research and recovery. `--preflight` validates the batch. `--send-only` claims validated candidates atomically before delivery.

| Weekly job | UTC schedule |
| --- | --- |
| Research | Sunday 18:00 |
| Recovery | Sunday 22:00 |
| Recovery | Monday 03:00 |
| Delivery | Monday 06:00 |

Failed research produces a nonzero task exit and an owner readiness report. All model calls use the server-side LiteLLM key. Weekly Google grounding wrappers are resolved to public publisher URLs before signal extraction; only source links present in this evidence can survive the grounding checks. The gateway must complete a web search for research. For private tips and newsroom fallback, Scoop checks publication dates from result metadata or the publisher’s article metadata. Unverified dates are rejected. Throttled requests receive longer backoff.

`deploy.sh` updates the API, digest task, scheduler targets, and scheduler task permissions. Terraform manages the schedules under `infra/`. The public HTTPS API origin is configured through `public_api_url` and supplies email feedback links.

The deployment script carries forward running task revisions during infrastructure preparation. Scheduler permissions cover the old and new revisions during the switch. Existing ALB attachments and ingress rules remain owned by the public routing setup. Deployment checks verify the requested API revision after ECS stabilizes.

Run the focused regression suite from the repository root with `PYTHONPATH=backend python3 -m pytest -q backend/test_llm_gateway.py backend/test_accounts.py backend/test_admin.py backend/test_readiness.py backend/test_submitted_signals.py`.

## Shared AI budget

Deploy [the private meter](infra/demo_budget/README.md) before the apps. Run the migrations to install the PostgreSQL ledger. The API and scheduled workers call the meter with a cost category and a receipt. A denied reservation stops the inference before any provider request is made. Local development can opt in with `DEMO_BUDGET=1` and an AWS session allowed to invoke the meter.

The shared UTC calendar-month limit is the lower of $100 or the dollar equivalent of €95. Automatic work pauses at 65% of that shared total. The digest task also enforces a $65 rolling provider-window cap, $8.50 for a weekly edition including both recoveries, $0.90 per weekday scan and $0.30 per brand run. A smaller provider budget lowers the automatic threshold. Individual UTC dates identify daily and brand work. The Monday delivery date identifies weekly work.

The original six schedules remain enabled. The weekday scan rotates through two companies per user. Each weekly run retains the existing rotating portfolio of up to 20 companies per user. A scheduled digest can perform up to two extra newsroom searches and one contact and one profile lookup per user. The scheduled job persists validated public results in PostgreSQL and reuses them across Sunday and Monday recovery jobs. A round-robin primary research pass covers all sampled portfolios before optional lookups. Failed searches are never cached as quiet accounts, and incomplete portfolios cannot pass as completed research. Private history, tips, ranking and recipients remain separate. Interactive company research can use two focused searches.

## Tech stack

- **Frontend**: Vanilla HTML/CSS/JS — GitHub Pages
- **Backend**: Python / FastAPI on ECS Fargate, scheduled through EventBridge
- **AI**: Weekly research batches up to four companies with gemini-2.5-flash for cited web evidence, retaining gemini-3.8-flash for individual retries and azure-gpt-4o-mini for structured extraction and duplicate review. Other research operations retain the configured Responses model. Each paid call first reserves funds with the shared budget service.
- **Database**: Amazon RDS PostgreSQL via asyncpg
- **Email**: Office 365 SMTP with Gmail fallback, HTML and plain-text versions


### Production access

The ECS task role reads the shared `solace-demos/litellm` secret using `LITELLM_SECRET_ARN`. Its JSON fields are `api_key` and `base_url`. The latter must be `https://lite-llm.mymaas.net/v1`. Rotate once at the primary in Frankfurt. Replication to Canada is automatic. Allow two minutes after replication for cached credentials to refresh and run a no-email check. Keep the prior credential valid until the new one has been verified. Never copy provider secrets into Terraform variables, browser settings, or GitHub Pages.

The public API remains behind API Gateway. Its HTTPS integration sends a dedicated origin header to the load balancer. The listener checks the origin hostname and header. When rotating the origin value, temporarily allow both values on the listener, update the integration, verify health and readiness, then remove the prior value. Port 8000 accepts traffic only from the load balancer security group. The shared listener also serves another application. Preserve unrelated host rules.

Delivery holds use `users.delivery_paused` and `delivery_pause_reason`. Weekly, breaking and direct sends respect the hold; tracked accounts remain intact. Re-enable a reviewed profile by clearing the flag. Explicit operator catch-up work has a separate $15 `repair` allowance and still respects the shared automatic monthly and provider-window limits. No recurring schedule uses this allowance. Catch-up scripts must select only recipients without a successful weekly delivery since Monday; validate candidates before claiming any send.
