"""SQLite storage and plain, explainable finance-analysis agents."""

import json
import sqlite3
import uuid
from contextlib import closing
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path


DATABASE_PATH = Path(__file__).parent / "data" / "finance.sqlite3"
LARGE_EXPENSE_CENTS = 100_000


def connect(database_path=DATABASE_PATH):
    connection = sqlite3.connect(database_path, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 10000")
    return connection


def initialize_database(database_path=DATABASE_PATH):
    Path(database_path).parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(database_path)) as db:
        db.executescript(
            """
            PRAGMA journal_mode = WAL;

            CREATE TABLE IF NOT EXISTS settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                account_name TEXT NOT NULL,
                opening_balance_cents INTEGER NOT NULL DEFAULT 0,
                currency TEXT NOT NULL DEFAULT 'USD'
            );

            CREATE TABLE IF NOT EXISTS transactions (
                id TEXT PRIMARY KEY,
                merchant TEXT NOT NULL,
                category TEXT NOT NULL,
                kind TEXT NOT NULL CHECK (kind IN ('expense', 'income')),
                amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
                status TEXT NOT NULL CHECK (status IN ('posted', 'pending')),
                description TEXT NOT NULL DEFAULT '',
                occurred_on TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS transactions_date_idx
                ON transactions (occurred_on DESC);
            CREATE INDEX IF NOT EXISTS transactions_category_idx
                ON transactions (category, status);

            CREATE TABLE IF NOT EXISTS budgets (
                category TEXT PRIMARY KEY,
                limit_cents INTEGER NOT NULL CHECK (limit_cents > 0),
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS workflow_runs (
                id TEXT PRIMARY KEY,
                status TEXT NOT NULL CHECK (status IN ('running', 'completed', 'failed')),
                started_at TEXT NOT NULL,
                completed_at TEXT,
                result_json TEXT,
                error TEXT
            );

            CREATE TABLE IF NOT EXISTS agent_events (
                id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL REFERENCES workflow_runs(id),
                agent TEXT NOT NULL,
                message TEXT NOT NULL,
                evidence_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS agent_events_run_idx
                ON agent_events (run_id, created_at);

            INSERT OR IGNORE INTO settings (id, account_name, opening_balance_cents, currency)
            VALUES (1, 'Operating account', 0, 'USD');
            """
        )
        db.commit()


def money_to_cents(value):
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError("Amount must be a positive number with up to two decimal places.") from None
    if not amount.is_finite() or amount <= 0 or amount.as_tuple().exponent < -2:
        raise ValueError("Amount must be a positive number with up to two decimal places.")
    return int(amount * 100)


def cents_to_money(cents):
    return round(cents / 100, 2)


def _validate_text(value, label, maximum):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > maximum:
        raise ValueError(f"{label} must contain between 1 and {maximum} characters.")
    return value.strip()


def _validate_date(value):
    if value is None:
        return date.today().isoformat()
    if not isinstance(value, str):
        raise ValueError("Date must use YYYY-MM-DD format.")
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise ValueError("Date must use YYYY-MM-DD format.") from None


def create_transaction(data, database_path=DATABASE_PATH):
    if not isinstance(data, dict):
        raise ValueError("Transaction must be a JSON object.")

    merchant = _validate_text(data.get("merchant"), "Merchant", 120)
    category = _validate_text(data.get("category"), "Category", 60).lower().replace(" ", "_")
    kind = data.get("kind", "expense")
    status = data.get("status", "posted")
    description = data.get("description", "")
    if kind not in ("expense", "income"):
        raise ValueError("Type must be expense or income.")
    if status not in ("posted", "pending"):
        raise ValueError("Status must be posted or pending.")
    if not isinstance(description, str) or len(description) > 300:
        raise ValueError("Description must be 300 characters or fewer.")

    transaction = {
        "id": str(uuid.uuid4()),
        "merchant": merchant,
        "category": category,
        "kind": kind,
        "amount": cents_to_money(money_to_cents(data.get("amount"))),
        "status": status,
        "description": description.strip(),
        "date": _validate_date(data.get("date")),
    }
    if transaction["status"] == "posted" and transaction["date"] > date.today().isoformat():
        raise ValueError("A posted transaction cannot have a future date.")
    with closing(connect(database_path)) as db:
        db.execute(
            """
            INSERT INTO transactions
                (id, merchant, category, kind, amount_cents, status, description, occurred_on, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                transaction["id"],
                transaction["merchant"],
                transaction["category"],
                transaction["kind"],
                money_to_cents(transaction["amount"]),
                transaction["status"],
                transaction["description"],
                transaction["date"],
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        db.commit()
    return transaction


def list_transactions(limit=50, category=None, status=None, database_path=DATABASE_PATH):
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
        raise ValueError("limit must be an integer from 1 to 100.")
    if status is not None and status not in ("posted", "pending"):
        raise ValueError("Status must be posted or pending.")

    conditions = []
    parameters = []
    if category:
        conditions.append("category = ?")
        parameters.append(category.lower().replace(" ", "_"))
    if status:
        conditions.append("status = ?")
        parameters.append(status)
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""

    with closing(connect(database_path)) as db:
        rows = db.execute(
            f"""
            SELECT id, merchant, category, kind, amount_cents, status, description, occurred_on
            FROM transactions {where}
            ORDER BY occurred_on DESC, created_at DESC LIMIT ?
            """,
            (*parameters, limit),
        ).fetchall()
    return [transaction_from_row(row) for row in rows]


def transaction_from_row(row):
    return {
        "id": row["id"],
        "merchant": row["merchant"],
        "category": row["category"],
        "kind": row["kind"],
        "amount": cents_to_money(row["amount_cents"]),
        "status": row["status"],
        "description": row["description"],
        "date": row["occurred_on"],
    }


def upsert_budget(category, amount, database_path=DATABASE_PATH):
    category = _validate_text(category, "Category", 60).lower().replace(" ", "_")
    limit_cents = money_to_cents(amount)
    updated_at = datetime.now(timezone.utc).isoformat()
    with closing(connect(database_path)) as db:
        db.execute(
            """
            INSERT INTO budgets (category, limit_cents, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(category) DO UPDATE SET
                limit_cents = excluded.limit_cents,
                updated_at = excluded.updated_at
            """,
            (category, limit_cents, updated_at),
        )
        db.commit()
    return {"category": category, "limit": cents_to_money(limit_cents)}


def get_overview(database_path=DATABASE_PATH):
    month = date.today().strftime("%Y-%m")
    with closing(connect(database_path)) as db:
        account = db.execute(
            "SELECT account_name, opening_balance_cents, currency FROM settings WHERE id = 1"
        ).fetchone()
        totals = db.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN kind = 'income' THEN amount_cents ELSE 0 END), 0) AS income,
                COALESCE(SUM(CASE WHEN kind = 'expense' THEN amount_cents ELSE 0 END), 0) AS expenses,
                COUNT(*) AS transaction_count
            FROM transactions
            WHERE status = 'posted' AND substr(occurred_on, 1, 7) = ?
            """,
            (month,),
        ).fetchone()
        all_time = db.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN kind = 'income' THEN amount_cents ELSE 0 END), 0) AS income,
                COALESCE(SUM(CASE WHEN kind = 'expense' THEN amount_cents ELSE 0 END), 0) AS expenses
            FROM transactions
            WHERE status = 'posted'
            """
        ).fetchone()
        pending = db.execute(
            "SELECT COUNT(*) AS count FROM transactions WHERE status = 'pending'"
        ).fetchone()["count"]
        budget_count = db.execute("SELECT COUNT(*) AS count FROM budgets").fetchone()["count"]
        budget_rows = db.execute(
            """
            SELECT budgets.category, budgets.limit_cents,
                   COALESCE(spend.spent_cents, 0) AS spent_cents
            FROM budgets
            LEFT JOIN (
                SELECT category, SUM(amount_cents) AS spent_cents
                FROM transactions
                WHERE status = 'posted' AND kind = 'expense'
                  AND substr(occurred_on, 1, 7) = ?
                GROUP BY category
            ) AS spend ON spend.category = budgets.category
            ORDER BY budgets.category
            """,
            (month,),
        ).fetchall()
        latest = db.execute(
            "SELECT id, status, started_at FROM workflow_runs ORDER BY started_at DESC LIMIT 1"
        ).fetchone()

    balance = account["opening_balance_cents"] + all_time["income"] - all_time["expenses"]
    budget_utilization = []
    for row in budget_rows:
        utilization = round(row["spent_cents"] * 100 / row["limit_cents"])
        budget_utilization.append(
            {
                "category": row["category"],
                "spent": cents_to_money(row["spent_cents"]),
                "limit": cents_to_money(row["limit_cents"]),
                "utilizationPercent": utilization,
            }
        )
    return {
        "accountName": account["account_name"],
        "currency": account["currency"],
        "balance": cents_to_money(balance),
        "monthlyIncome": cents_to_money(totals["income"]),
        "monthlyExpenses": cents_to_money(totals["expenses"]),
        "transactionCount": totals["transaction_count"],
        "pendingCount": pending,
        "budgetCount": budget_count,
        "budgetUtilization": budget_utilization,
        "month": month,
        "latestWorkflow": dict(latest) if latest else None,
    }


def _record_event(db, run_id, agent, message, evidence):
    db.execute(
        """
        INSERT INTO agent_events (id, run_id, agent, message, evidence_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            str(uuid.uuid4()),
            run_id,
            agent,
            message,
            json.dumps(evidence),
            datetime.now(timezone.utc).isoformat(),
        ),
    )


def _month_spend(db, month):
    return db.execute(
        """
        SELECT category, SUM(amount_cents) AS spent_cents, COUNT(*) AS transaction_count
        FROM transactions
        WHERE status = 'posted' AND kind = 'expense' AND substr(occurred_on, 1, 7) = ?
        GROUP BY category
        """,
        (month,),
    ).fetchall()


def _transaction_agent(db, month):
    rows = db.execute(
        """
        SELECT COUNT(*) AS count,
               COALESCE(SUM(amount_cents), 0) AS expenses_cents
        FROM transactions
        WHERE status = 'posted' AND kind = 'expense' AND substr(occurred_on, 1, 7) = ?
        """,
        (month,),
    ).fetchone()
    categories = _month_spend(db, month)
    return {
        "month": month,
        "transactionCount": rows["count"],
        "expenses": cents_to_money(rows["expenses_cents"]),
        "categories": [
            {
                "category": row["category"],
                "expenses": cents_to_money(row["spent_cents"]),
                "transactionCount": row["transaction_count"],
            }
            for row in categories
        ],
    }


def _risk_agent(db, month):
    large = db.execute(
        """
        SELECT id, merchant, amount_cents, occurred_on
        FROM transactions
        WHERE status = 'posted' AND kind = 'expense'
          AND amount_cents >= ? AND substr(occurred_on, 1, 7) = ?
        ORDER BY amount_cents DESC
        """,
        (LARGE_EXPENSE_CENTS, month),
    ).fetchall()
    duplicates = db.execute(
        """
        SELECT a.id AS transaction_id, b.id AS matched_id, a.merchant,
               a.amount_cents, a.occurred_on
        FROM transactions AS a
        JOIN transactions AS b
          ON a.id < b.id AND a.merchant = b.merchant
          AND a.amount_cents = b.amount_cents AND a.occurred_on = b.occurred_on
        WHERE a.status = 'posted' AND b.status = 'posted'
          AND a.kind = 'expense' AND b.kind = 'expense'
          AND substr(a.occurred_on, 1, 7) = ?
        """,
        (month,),
    ).fetchall()
    return {
        "largeExpenses": [
            {
                "transactionId": row["id"],
                "merchant": row["merchant"],
                "amount": cents_to_money(row["amount_cents"]),
                "date": row["occurred_on"],
            }
            for row in large
        ],
        "possibleDuplicates": [
            {
                "transactionId": row["transaction_id"],
                "matchedTransactionId": row["matched_id"],
                "merchant": row["merchant"],
                "amount": cents_to_money(row["amount_cents"]),
                "date": row["occurred_on"],
            }
            for row in duplicates
        ],
    }


def _budget_agent(db, month):
    budgets = db.execute(
        """
        SELECT budgets.category, budgets.limit_cents,
               COALESCE(spend.spent_cents, 0) AS spent_cents
        FROM budgets
        LEFT JOIN (
            SELECT category, SUM(amount_cents) AS spent_cents
            FROM transactions
            WHERE status = 'posted' AND kind = 'expense'
              AND substr(occurred_on, 1, 7) = ?
            GROUP BY category
        ) AS spend ON spend.category = budgets.category
        ORDER BY budgets.category
        """,
        (month,),
    ).fetchall()

    results = []
    for row in budgets:
        utilization = round(row["spent_cents"] * 100 / row["limit_cents"])
        status = "over_budget" if utilization >= 100 else "watch" if utilization >= 80 else "on_track"
        results.append(
            {
                "category": row["category"],
                "budget": cents_to_money(row["limit_cents"]),
                "spent": cents_to_money(row["spent_cents"]),
                "utilizationPercent": utilization,
                "status": status,
            }
        )
    return results


def _report_agent(spending, risks, budgets):
    recommendations = []
    for budget in budgets:
        if budget["status"] == "over_budget":
            recommendations.append(
                {
                    "priority": "high",
                    "title": f"{budget['category']} is over budget",
                    "detail": f"Spending is at {budget['utilizationPercent']}% of its monthly limit.",
                }
            )
        elif budget["status"] == "watch":
            recommendations.append(
                {
                    "priority": "medium",
                    "title": f"{budget['category']} is nearing its budget",
                    "detail": f"Spending is at {budget['utilizationPercent']}% of its monthly limit.",
                }
            )
    if risks["possibleDuplicates"]:
        recommendations.append(
            {
                "priority": "high",
                "title": "Check possible duplicate expenses",
                "detail": f"{len(risks['possibleDuplicates'])} matching expense pair(s) need review.",
            }
        )
    if risks["largeExpenses"]:
        recommendations.append(
            {
                "priority": "medium",
                "title": "Review large expenses",
                "detail": (
                    f"{len(risks['largeExpenses'])} expense(s) of at least $1,000 "
                    "may need approval evidence."
                ),
            }
        )
    if not recommendations:
        recommendations.append(
            {
                "priority": "low",
                "title": "No review items found",
                "detail": f"Reviewed {spending['transactionCount']} posted expenses this month.",
            }
        )
    return recommendations


def run_finance_review(database_path=DATABASE_PATH):
    run_id = str(uuid.uuid4())
    started_at = datetime.now(timezone.utc).isoformat()
    month = date.today().strftime("%Y-%m")
    with closing(connect(database_path)) as db:
        db.execute(
            "INSERT INTO workflow_runs (id, status, started_at) VALUES (?, 'running', ?)",
            (run_id, started_at),
        )
        db.commit()

        try:
            spending = _transaction_agent(db, month)
            _record_event(
                db, run_id, "transaction_analyst",
                "Summarized this month's posted expenses by category.", spending,
            )
            risks = _risk_agent(db, month)
            _record_event(
                db, run_id, "risk_analyst",
                "Checked for large expenses and same-day merchant/amount matches.", risks,
            )
            budgets = _budget_agent(db, month)
            _record_event(
                db, run_id, "budget_analyst",
                "Compared this month's category spend with configured budgets.", {"budgets": budgets},
            )
            recommendations = _report_agent(spending, risks, budgets)
            _record_event(
                db, run_id, "reporting_agent",
                "Created prioritized items for a person to review.",
                {"recommendations": recommendations},
            )
            completed_at = datetime.now(timezone.utc).isoformat()
            result = {
                "runId": run_id,
                "status": "completed",
                "startedAt": started_at,
                "completedAt": completed_at,
                "spending": spending,
                "risks": risks,
                "budgets": budgets,
                "recommendations": recommendations,
                "notice": "Findings are for review; they do not authorize payments or replace financial advice.",
            }
            db.execute(
                """
                UPDATE workflow_runs
                SET status = 'completed', completed_at = ?, result_json = ?
                WHERE id = ?
                """,
                (completed_at, json.dumps(result), run_id),
            )
            db.commit()
            return get_workflow(run_id, database_path)
        except Exception as error:
            db.rollback()
            completed_at = datetime.now(timezone.utc).isoformat()
            db.execute(
                """
                UPDATE workflow_runs SET status = 'failed', completed_at = ?, error = ?
                WHERE id = ?
                """,
                (completed_at, str(error), run_id),
            )
            db.commit()
            raise


def get_workflow(run_id, database_path=DATABASE_PATH):
    with closing(connect(database_path)) as db:
        run = db.execute(
            """
            SELECT id, status, started_at, completed_at, result_json, error
            FROM workflow_runs WHERE id = ?
            """,
            (run_id,),
        ).fetchone()
        if not run:
            return None
        events = db.execute(
            """
            SELECT agent, message, evidence_json, created_at
            FROM agent_events WHERE run_id = ? ORDER BY created_at, rowid
            """,
            (run_id,),
        ).fetchall()
    return {
        "id": run["id"],
        "status": run["status"],
        "startedAt": run["started_at"],
        "completedAt": run["completed_at"],
        "result": json.loads(run["result_json"]) if run["result_json"] else None,
        "error": run["error"],
        "events": [
            {
                "agent": row["agent"],
                "message": row["message"],
                "evidence": json.loads(row["evidence_json"]),
                "createdAt": row["created_at"],
            }
            for row in events
        ],
    }


def list_workflows(database_path=DATABASE_PATH):
    with closing(connect(database_path)) as db:
        rows = db.execute(
            """
            SELECT id, status, started_at, completed_at
            FROM workflow_runs ORDER BY started_at DESC LIMIT 20
            """
        ).fetchall()
    return [dict(row) for row in rows]
