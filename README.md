# Multi-Agent Finance Orchestrator

A finance operations application for tracking income and expenses, managing monthly category budgets, and coordinating finance analysis with an LLM, MCP tools, and enterprise agents over A2A. A browser dashboard, JSON API, local finance tools, and saved orchestration traces use the same SQLite records.

## Quickstart

**Requirements:** Python 3.10 or newer. The runtime uses only Python's standard library.

Try the deterministic demo ledger (seeded only when the database is empty):

```bash
# macOS / Linux
python3 app.py --demo
```

```powershell
# Windows PowerShell
py app.py --demo
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000). The demo includes income,
recurring software spend, a category increase, possible duplicates, a large
expense, budgets, and a pending transaction. To seed without starting the server:

```bash
python3 app.py --seed-demo
```

For an empty ledger, omit `--demo`. The database is created at
`data/finance.sqlite3` by default.

```bash
HOST=127.0.0.1 PORT=8000 DATABASE_PATH=./data/finance.sqlite3 CURRENCY=EUR python3 app.py
```

```powershell
$env:HOST = "127.0.0.1"
$env:PORT = "8000"
$env:DATABASE_PATH = ".\data\finance.sqlite3"
$env:CURRENCY = "EUR"
py app.py
```

Run the tests:

```bash
python3 -m unittest discover -s tests -v
```

There are no runtime packages to install. You can also install the console
entry point from a checkout with `python3 -m pip install .`, then run
`finance-orchestrator --demo`.

### Docker

```bash
docker compose up --build
```

Compose publishes the dashboard only on `127.0.0.1:8000` and stores SQLite data
in a named volume. Set `DEMO_MODE=1` for demo data or `FINANCE_API_TOKEN` to
require a bearer token for API, MCP, and A2A routes.

## Architecture

```mermaid
flowchart LR
    User["Browser dashboard"] --> HTTP["app.py<br/>REST · MCP · A2A · security headers"]
    API["API clients"] --> HTTP
    HTTP --> Finance["finance.py<br/>ledger · budgets · deterministic review"]
    HTTP --> Orchestrator["orchestrator.py<br/>LLM planning · validation · traces"]
    Finance --> DB[("SQLite<br/>integer cents · audit events")]
    Orchestrator --> DB
    Orchestrator --> LLM["OpenAI-compatible LLM"]
    Orchestrator --> MCP["Read-only MCP tools"]
    Orchestrator --> A2A["A2A agents"]
```

## How it works

1. The dashboard sends ordinary HTTP requests to `app.py`.
2. `app.py` validates requests and routes them to the functions in `finance.py` or the coordinator in `orchestrator.py`.
3. `finance.py` stores transactions, budgets, deterministic review runs, and LLM orchestration traces in SQLite.
4. The finance review remains an explainable, deterministic workflow: transaction totals, risk checks, budget comparison, and a report. Every step is saved with evidence.
5. In the Agent workspace, an LLM chooses the next action from discovered, read-only MCP tools and configured A2A agents. It receives each result before choosing another action, then synthesizes an answer. Decisions, delegations, results, and failures are saved and can be reopened.

The deterministic analysts use explicit, configurable rules. Defaults flag a
large expense at or above 1,000 currency units, possible duplicates with the
same normalised merchant, amount, and date, recurring merchant/category/amount
patterns across months, and category spend at least 50% above its previous
three-month average. Budget status uses exact posted spend divided by the
monthly limit: below the configured watch threshold (80% by default) is on
track, at or above it needs watching, and 100% or above is over budget. Each
budget also includes a clearly labelled linear month-end projection based on
elapsed days. These flags request human review; they do not prove wrongdoing
or authorize payments.

### Category budget alerts

Each budget can carry its own alert thresholds: `warnPercent` (default: the
`budgetWatchPercent` setting, 80%) and `alertPercent` (default: 100%). Set
them when saving a budget, omit them to keep the current values, or pass
`null` to clear a threshold back to its default; the warning threshold must
stay below the alert threshold.

```bash
curl -X POST http://127.0.0.1:8000/api/budgets \
  -H 'Content-Type: application/json' \
  -d '{"category":"software","limit":500,"warnPercent":70,"alertPercent":95}'
curl 'http://127.0.0.1:8000/api/budgets/alerts'
```

`GET /api/budgets/alerts` evaluates the current month (or `?month=YYYY-MM`)
and returns one persisted alert per category, month, and level (`warning` or
`critical`), with spent, pending, remaining, over-by, and utilisation
figures plus a summary count. Posted spend decides whether a threshold is
crossed; pending spend is reported on the alert but never triggers one.
Re-evaluating refreshes figures instead of duplicating alerts, an alert
resolves itself once spend falls back below its threshold, and crossing
again reopens it. Filter with `status` (`active`, `acknowledged`,
`resolved`) and `level`, pass `evaluate=false` to read stored alerts without
re-evaluating, or trigger evaluation explicitly with
`POST /api/budgets/alerts/evaluate` and an optional `{"month":"YYYY-MM"}`
body. Acknowledge an open alert with
`POST /api/budgets/alerts/{id}/acknowledge`; the acknowledgement survives
re-evaluation while the alert still applies. The dashboard lists open
alerts next to the budget status, and every finance review evaluates alerts
and includes them as `budgetAlerts` in its result. Alerts are notifications
for review only — nothing is sent anywhere and no payment is blocked.

## LLM and enterprise agent orchestration

The Agent workspace is an actual LLM-backed coordinator, separate from the deterministic finance review. It repeatedly asks the configured model for one next action, validates that action against capabilities discovered for this run, executes it, and returns the result to the model. The coordinator stops after five tool/delegation actions and asks the model to synthesize the available evidence.

Configure an OpenAI-compatible chat-completions endpoint and model before starting the application. For example, in PowerShell:

```powershell
$env:LLM_BASE_URL = "https://api.openai.com/v1"
$env:LLM_MODEL = "gpt-4o-mini"
$env:LLM_API_KEY = "<your provider key>"
```

`LLM_API_KEY` is optional for gateways that do not use bearer authentication. The model endpoint must support chat completions and JSON-object responses. Keys are read from the process environment and are not returned by the status API or stored in orchestration traces.

For a self-hosted model on the same machine, an OpenAI-compatible loopback endpoint such as `http://127.0.0.1:11434/v1` is also allowed without an API key. Remote model, MCP, and A2A endpoints must use HTTPS.

Add remote MCP servers and A2A agents with JSON arrays in environment variables. Configure credentials by environment-variable *name*, never by putting tokens in the JSON:

```powershell
$env:FINANCE_MCP_TOKEN = "<MCP bearer token>"
$env:MCP_SERVERS = '[{"name":"finance-warehouse","url":"https://mcp.example.com/mcp","token_env":"FINANCE_MCP_TOKEN"}]'

$env:PROCUREMENT_A2A_TOKEN = "<A2A bearer token>"
$env:A2A_AGENTS = '[{"name":"procurement","card_url":"https://agents.example.com/.well-known/agent-card.json","token_env":"PROCUREMENT_A2A_TOKEN"}]'
```

`MCP_SERVERS` entries require unique names and an HTTP(S) `url`. Remote MCP clients negotiate a protocol version and session, discover tools, and expose only tools whose server declares `annotations.readOnlyHint: true`. This MCP annotation is a server-provided declaration, not a security guarantee: connect only trusted MCP servers and enforce read-only permissions on the server as well. The local finance MCP adapter similarly exposes only cash-flow and transaction-listing tools to the coordinator. Tool arguments are checked against each discovered JSON schema before execution.

`A2A_AGENTS` entries require unique names and an HTTP(S) `card_url`. The coordinator fetches each agent card, checks that its task endpoint is on the same origin, and delegates with A2A `message/send`. Delegation requests are limited to analysis by the coordinator prompt; connect only trusted agents with appropriate permissions, because a remote A2A agent remains responsible for its own behavior.

The status endpoint `/api/agent/status` reports the configured model name and integration names, not credentials. The workspace shows the available connections and whether the model is configured. Orchestration runs are available at `POST /api/agent/runs`, `GET /api/agent/runs`, and `GET /api/agent/runs/{id}`. Each trace records the user request, LLM decisions, MCP/A2A targets, results, failures, and final answer. Responses are time-bounded, limited to 1 MB, and the coordinator cannot select MCP tools that are not marked read-only. This is analysis support, not an approval or payment system.

Requests and retrieved evidence are sent to the configured LLM and selected external agents. Do not connect this application to services or send records that are not approved for those providers. The app binds to localhost by default; set `FINANCE_API_TOKEN` and protect the database and integrations before network deployment.

Money is stored as integer cents. Monthly totals use the current calendar month, and the balance reflects all posted income and expenses since the ledger began. To record opening funds, add an income transaction. Pending transactions are not included in the balance or spend totals; marking one posted updates its balance impact and creates a transaction audit event. It does not send money.

## Configuration

See [`.env.example`](.env.example) for a copyable starting point. The application
reads environment variables directly; it does not load `.env` files itself.

| Variable | Default | Purpose |
| --- | --- | --- |
| `HOST` / `PORT` | `127.0.0.1` / `8000` | Listen address |
| `DATABASE_PATH` | `data/finance.sqlite3` | SQLite database location |
| `CURRENCY` | stored setting (`USD` initially) | Three-letter ISO currency applied at startup |
| `DEMO_MODE` | off | Seed demo data when the database is empty |
| `FINANCE_API_TOKEN` | unset | Require `Authorization: Bearer …` for protected routes |
| `PUBLIC_URL` | request origin | Validated public origin used in protocol discovery |
| `LOG_FORMAT` / `LOG_LEVEL` | `text` / `INFO` | `json` enables structured request logs with request IDs |
| `ALLOW_INSECURE_NETWORK` | off | Explicit trusted-proxy override for non-loopback binds without a token |
| `LLM_BASE_URL` / `LLM_MODEL` / `LLM_API_KEY` | unset | OpenAI-compatible orchestrator model |
| `MCP_SERVERS` / `A2A_AGENTS` | `[]` | JSON integration configuration; credentials referenced by env-var name |

Currency and review thresholds can also be changed at runtime:

```bash
curl -X PUT http://127.0.0.1:8000/api/settings \
  -H 'Content-Type: application/json' \
  -d '{"currency":"EUR","largeExpenseThreshold":750,"budgetWatchPercent":75}'
```

## Interfaces

| Interface | Routes | Purpose |
| --- | --- | --- |
| Web application | `/` | Manage a ledger, set category budgets, and review findings |
| REST API | `/api/overview`, `/api/transactions`, `/api/reports/categories`, `/api/budgets`, `/api/budgets/alerts`, `/api/workflows`, `/api/settings` | Integrate finance records and reviews with other services |
| LLM orchestrator | `/api/agent/status`, `/api/agent/runs` | Plan read-only MCP calls, delegate to A2A agents, and inspect persisted traces |
| Ledger operations | `/api/transactions/import`, `/api/transactions/export`, `/api/transactions/{id}`, `/api/transactions/{id}/post`, `/api/transactions/{id}/events` | Import/export statements, edit or delete records, and reconcile pending transactions |
| MCP | `POST /mcp` | JSON-RPC `initialize`, `tools/list`, and `tools/call` (2025-06-18) |
| A2A | `/.well-known/agent-card.json`, `POST /a2a` | Discover the finance agent, submit a message, and retrieve its task |

`GET /api/reports/categories` returns totals per category and kind, with transaction count, average amount, and each category's share of its kind's total. It accepts the same inclusive `from`/`to` date range, an optional `kind` (`expense` or `income`), and `status`: `posted` (the default, so pending items do not distort spend reports), `pending`, or `all`. Invalid dates, kinds, and statuses are rejected with a 400 error.

`GET /api/protocols` lists the MCP, A2A, and orchestrator endpoints. MCP exposes `get_cashflow_summary`, `list_transactions`, `record_transaction`, and `run_finance_review`; clients negotiate protocol version `2025-06-18` during `initialize` and send the returned `MCP-Protocol-Version` header on later requests. A2A accepts `message/send` and `tasks/get` JSON-RPC requests. The inbound finance A2A skill runs the deterministic finance review; the outbound enterprise-agent delegation is performed by the LLM orchestrator.

Transaction listing supports server-side `search`, `category`, `status`, and
`kind` filters plus an inclusive `from`/`to` date range (`YYYY-MM-DD`; either
bound may be omitted) with `limit`/`offset` pagination. Responses include
`total` and `nextOffset`. An invalid date, or a `from` after `to`, is rejected
with a 400 error naming the problem. Health routes are `/api/health/live` for liveness and
`/api/health/ready` for database readiness.

The ledger supports CSV import and export at `POST /api/transactions/import` and `GET /api/transactions/export`. Export accepts the same inclusive `from`/`to` date range as the listing, so a single month or statement period can be exported on its own; the dashboard's date filters apply to both the ledger and its Export CSV button. CSV imports require `merchant`, `category`, and `amount` columns; `kind`, `status`, `date`, and `description` are optional. Imports validate the entire file before writing, so a bad row cannot leave a partial import. Re-importing the same set of transactions is detected and skipped to prevent accidentally duplicating a statement. Files may contain up to 500 records. Exports escape spreadsheet formula cells while preserving their values when imported back. The dashboard plots six months of posted income and expenses, filters the ledger by category and status, and lets you reopen saved review traces.

Pending transactions can be marked posted from the ledger or with `POST /api/transactions/{id}/post`. The change is conditional, rejects future-dated transactions, affects the balance only once, and records the before/after status in the audit trail. Read that trail with `GET /api/transactions/{id}/events`.

Individual transactions support `GET /api/transactions/{id}`,
`PATCH /api/transactions/{id}` for partial updates (any of `merchant`,
`category`, `kind`, `amount`, `status`, `description`, `date`), and
`DELETE /api/transactions/{id}`. Updates are validated like new records,
reject future dates for posted transactions, and record the changed field
names as an `updated` audit event; an update that changes nothing adds no
event. Deleting removes the transaction together with its audit trail and
returns the removed record, so export first if you need a copy. The
dashboard offers a Delete button per ledger row.

Example REST requests:

```bash
curl http://127.0.0.1:8000/api/overview
curl 'http://127.0.0.1:8000/api/transactions?search=cloud&limit=20&offset=0'
curl 'http://127.0.0.1:8000/api/transactions?from=2026-11-01&to=2026-11-30'
curl 'http://127.0.0.1:8000/api/transactions/export?from=2026-11-01&to=2026-11-30'
curl 'http://127.0.0.1:8000/api/reports/categories?from=2026-11-01&to=2026-11-30&kind=expense'
curl -X POST http://127.0.0.1:8000/api/workflows \
  -H 'Content-Type: application/json' -d '{}'
```

More requests are in [`examples/api.http`](examples/api.http), and
[`examples/transactions.csv`](examples/transactions.csv) can be imported from
the dashboard. PowerShell equivalents:

```powershell
Invoke-RestMethod http://127.0.0.1:8000/api/overview
Invoke-RestMethod http://127.0.0.1:8000/api/transactions

$transaction = @{
  merchant = "Office supply company"
  category = "office"
  kind = "expense"
  amount = 42.50
  status = "posted"
  description = "Printer paper"
}
Invoke-RestMethod http://127.0.0.1:8000/api/transactions -Method Post `
  -ContentType "application/json" -Body ($transaction | ConvertTo-Json)

$budget = @{ category = "office"; limit = 500 }
Invoke-RestMethod http://127.0.0.1:8000/api/budgets -Method Post `
  -ContentType "application/json" -Body ($budget | ConvertTo-Json)

Invoke-RestMethod http://127.0.0.1:8000/api/workflows -Method Post
```

For CSV import, post the file as `text/csv`:

```powershell
Invoke-WebRequest http://127.0.0.1:8000/api/transactions/import -Method Post `
  -ContentType "text/csv" -InFile ".\transactions.csv"
Invoke-WebRequest http://127.0.0.1:8000/api/transactions/export -OutFile ".\finance-transactions.csv"
```

## Project structure

```text
app.py              HTTP routes, MCP/A2A adapters, and application startup
finance.py          SQLite schema, finance records, and four deterministic analysis steps
orchestrator.py     LLM planner, remote MCP/A2A clients, validation, and trace persistence
web/
  index.html         Dashboard structure and transaction/budget forms
  app.js             Browser requests and display updates
  styles.css         Responsive visual styles
examples/           Sample CSV and HTTP requests
tests/
  test_app.py        Storage, reconciliation, CSV, analysis, MCP, and inbound A2A tests
  test_improvements.py
                     Settings, demo data, search, forecasts, auth, and HTTP hardening
  test_orchestrator.py
                     LLM planning, read-only MCP, outbound A2A, config, and audit tests
```

## Operational notes and troubleshooting

The application binds to `127.0.0.1` by default. A non-loopback bind is refused
unless `FINANCE_API_TOKEN` is set or `ALLOW_INSECURE_NETWORK=1` is explicitly
used behind a trusted proxy. Responses include security headers and an
`X-Request-ID`; set `LOG_FORMAT=json` for structured logs. Before sharing the
service or using real financial records, add HTTPS, authenticated users/access
control, backups, audit retention, and protected deployment. See
[`SECURITY.md`](SECURITY.md).

Common issues:

- **Port already in use:** choose another port, for example `PORT=8001 python3 app.py`.
- **Demo data did not appear:** seeding is intentionally skipped when transactions already exist. Use a new `DATABASE_PATH` for a separate demo database.
- **401 responses:** `FINANCE_API_TOKEN` is set; send `Authorization: Bearer <token>`. The dashboard prompts once per browser session.
- **Agent workspace unavailable:** configure `LLM_BASE_URL` and `LLM_MODEL`; deterministic reviews work without an LLM.
- **Protocol URLs show the wrong host:** set `PUBLIC_URL` to the exact public origin, without a path.

The current analysis is deterministic decision support, not accounting advice, an
approval system, or a payment processor.
