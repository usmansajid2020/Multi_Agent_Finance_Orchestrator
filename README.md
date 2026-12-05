# Finance Operations

A lightweight finance operations application for tracking income and expenses, managing monthly category budgets, and reviewing an auditable analysis from a small team of finance agents. A browser dashboard, JSON API, MCP tools, and A2A tasks all use the same SQLite records and review workflow.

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
2. `app.py` validates requests and routes them to the functions in `finance.py`.
3. `finance.py` stores transactions, budgets, review runs, and evidence in SQLite.
4. A finance review runs four small, sequential functions: transaction totals, risk checks, budget comparison, and a report. Every step is saved with its evidence.
5. The same review is available through the REST API, the MCP tool `run_finance_review`, and an A2A task.

The analysts use explicit rules: a large expense is at least $1,000, and a possible duplicate has the same merchant, amount, and date as another posted expense. Budget status is based on posted expense amounts divided by the monthly limit: below 80% is on track, 80–99% needs watching, and 100% or above is over budget. These flags request human review; they do not prove wrongdoing or authorize payments.

Money is stored as integer cents. Monthly totals use the current calendar month. The account balance starts at zero and is calculated from posted income and expenses. To record the starting funds, add an income transaction. Pending transactions are not included in the balance or spend totals.

## Interfaces

| Interface | Routes | Purpose |
| --- | --- | --- |
| Web application | `/` | Manage a ledger, set category budgets, and review findings |
| REST API | `/api/overview`, `/api/transactions`, `/api/budgets`, `/api/workflows` | Integrate finance records and reviews with other services |
| MCP | `POST /mcp` | JSON-RPC `initialize`, `tools/list`, and `tools/call` (2025-06-18) |
| A2A | `/.well-known/agent-card.json`, `POST /a2a` | Discover the finance agent, submit a message, and retrieve its task |

`GET /api/protocols` lists the MCP and A2A endpoints. MCP exposes `get_cashflow_summary`, `list_transactions`, and `run_finance_review`; clients negotiate protocol version `2025-06-18` during `initialize` and send the returned `MCP-Protocol-Version` header on later requests. A2A accepts `message/send` and `tasks/get` JSON-RPC requests.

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

## Project structure

```text
app.py              HTTP routes, MCP/A2A adapters, and application startup
finance.py          SQLite schema, finance records, and four analysis steps
web/
  index.html         Dashboard structure and transaction/budget forms
  app.js             Browser requests and display updates
  styles.css         Responsive visual styles
tests/
  test_app.py        Storage, REST dispatch, analysis, MCP, and A2A tests
```

## Operational notes

The application binds to `127.0.0.1` by default and has no authentication. Before sharing it on a network or using real financial records, add authenticated users, access control, backups, audit retention, and protected deployment behind HTTPS. The current analysis is deterministic decision support, not accounting advice, an approval system, or a payment processor.
