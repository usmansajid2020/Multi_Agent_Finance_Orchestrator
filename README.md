# Multi-Agent Finance Orchestrator

A finance operations application for tracking income and expenses, managing monthly category budgets, and coordinating finance analysis with an LLM, MCP tools, and enterprise agents over A2A. A browser dashboard, JSON API, local finance tools, and saved orchestration traces use the same SQLite records.

## Run it

**Requirements:** Python 3.10 or newer. The application uses only Python's standard library.

```powershell
python app.py
```

On Windows, if `python` is not on `PATH`, run the installed interpreter directly:

```powershell
& "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe" app.py
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000). The database is created automatically at `data/finance.sqlite3`. Override its location and the listen address with environment variables:

```powershell
$env:DATABASE_PATH = ".\data\finance.sqlite3"
$env:HOST = "127.0.0.1"
$env:PORT = "8000"
python app.py
```

Run the tests:

```powershell
python -m unittest discover -s tests -v
```

There are no packages to install.

## How it works

1. The dashboard sends ordinary HTTP requests to `app.py`.
2. `app.py` validates requests and routes them to the functions in `finance.py` or the coordinator in `orchestrator.py`.
3. `finance.py` stores transactions, budgets, deterministic review runs, and LLM orchestration traces in SQLite.
4. The finance review remains an explainable, deterministic workflow: transaction totals, risk checks, budget comparison, and a report. Every step is saved with evidence.
5. In the Agent workspace, an LLM chooses the next action from discovered, read-only MCP tools and configured A2A agents. It receives each result before choosing another action, then synthesizes an answer. Decisions, delegations, results, and failures are saved and can be reopened.

The deterministic analysts use explicit rules: a large expense is at least $1,000, and a possible duplicate has the same merchant, amount, and date as another posted expense. Budget status is based on posted expense amounts divided by the monthly limit: below 80% is on track, 80–99% needs watching, and 100% or above is over budget. These flags request human review; they do not prove wrongdoing or authorize payments.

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

Requests and retrieved evidence are sent to the configured LLM and selected external agents. Do not connect this application to services or send records that are not approved for those providers. The app binds to localhost by default and has no authentication; protect the database and integrations before deployment.

Money is stored as integer cents. Monthly totals use the current calendar month, and the balance reflects all posted income and expenses since the ledger began. To record opening funds, add an income transaction. Pending transactions are not included in the balance or spend totals; marking one posted updates its balance impact and creates a transaction audit event. It does not send money.

## Interfaces

| Interface | Routes | Purpose |
| --- | --- | --- |
| Web application | `/` | Manage a ledger, set category budgets, and review findings |
| REST API | `/api/overview`, `/api/transactions`, `/api/budgets`, `/api/workflows` | Integrate finance records and reviews with other services |
| LLM orchestrator | `/api/agent/status`, `/api/agent/runs` | Plan read-only MCP calls, delegate to A2A agents, and inspect persisted traces |
| Ledger operations | `/api/transactions/import`, `/api/transactions/export`, `/api/transactions/{id}/post`, `/api/transactions/{id}/events` | Import/export statements and reconcile pending transactions |
| MCP | `POST /mcp` | JSON-RPC `initialize`, `tools/list`, and `tools/call` (2025-06-18) |
| A2A | `/.well-known/agent-card.json`, `POST /a2a` | Discover the finance agent, submit a message, and retrieve its task |

`GET /api/protocols` lists the MCP, A2A, and orchestrator endpoints. MCP exposes `get_cashflow_summary`, `list_transactions`, `record_transaction`, and `run_finance_review`; clients negotiate protocol version `2025-06-18` during `initialize` and send the returned `MCP-Protocol-Version` header on later requests. A2A accepts `message/send` and `tasks/get` JSON-RPC requests. The inbound finance A2A skill runs the deterministic finance review; the outbound enterprise-agent delegation is performed by the LLM orchestrator.

The ledger supports CSV import and export at `POST /api/transactions/import` and `GET /api/transactions/export`. CSV imports require `merchant`, `category`, and `amount` columns; `kind`, `status`, `date`, and `description` are optional. Imports validate the entire file before writing, so a bad row cannot leave a partial import. Re-importing the same set of transactions is detected and skipped to prevent accidentally duplicating a statement. Files may contain up to 500 records. Exports escape spreadsheet formula cells while preserving their values when imported back. The dashboard plots six months of posted income and expenses, filters the ledger by category and status, and lets you reopen saved review traces.

Pending transactions can be marked posted from the ledger or with `POST /api/transactions/{id}/post`. The change is conditional, rejects future-dated transactions, affects the balance only once, and records the before/after status in the audit trail. Read that trail with `GET /api/transactions/{id}/events`.

Example REST requests:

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
tests/
  test_app.py        Storage, reconciliation, CSV, analysis, MCP, and inbound A2A tests
  test_orchestrator.py
                     LLM planning, read-only MCP, outbound A2A, config, and audit tests
```

## Operational notes

The application binds to `127.0.0.1` by default and has no authentication. Before sharing it on a network or using real financial records, add authenticated users, access control, backups, audit retention, and protected deployment behind HTTPS. The current analysis is deterministic decision support, not accounting advice, an approval system, or a payment processor.
