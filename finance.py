"""SQLite storage and plain, explainable finance-analysis agents."""

import json
import hashlib
import sqlite3
import uuid
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path


DATABASE_PATH = Path(__file__).parent / "data" / "finance.sqlite3"
LARGE_EXPENSE_CENTS = 100_000
MAX_AMOUNT_CENTS = 9_000_000_000_000_000_000


class TransactionNotFoundError(Exception):
    pass


class TransactionStateConflictError(Exception):
    pass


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

            CREATE TABLE IF NOT EXISTS import_batches (
                fingerprint TEXT PRIMARY KEY,
                resolved_fingerprint TEXT NOT NULL UNIQUE,
                imported_count INTEGER NOT NULL,
                imported_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS transaction_events (
                id TEXT PRIMARY KEY,
                transaction_id TEXT NOT NULL REFERENCES transactions(id),
                event_type TEXT NOT NULL CHECK (event_type IN ('created', 'imported', 'posted')),
                previous_status TEXT,
                new_status TEXT NOT NULL CHECK (new_status IN ('posted', 'pending')),
                details TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS transaction_events_transaction_idx
                ON transaction_events (transaction_id, created_at);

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

            CREATE TABLE IF NOT EXISTS orchestrator_runs (
                id TEXT PRIMARY KEY,
                status TEXT NOT NULL CHECK (status IN ('running', 'completed', 'failed')),
                user_request TEXT NOT NULL,
                plan_json TEXT,
                answer TEXT,
                error TEXT,
                started_at TEXT NOT NULL,
                completed_at TEXT
            );
            CREATE TABLE IF NOT EXISTS orchestrator_events (
                id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL REFERENCES orchestrator_runs(id),
                agent TEXT NOT NULL,
                action TEXT NOT NULL,
                target TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('completed', 'failed')),
                detail TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS orchestrator_events_run_idx
                ON orchestrator_events (run_id, created_at);

            INSERT OR IGNORE INTO settings (id, account_name, opening_balance_cents, currency)
            VALUES (1, 'Operating account', 0, 'USD');
            """
        )
        import_columns = {
            row["name"] for row in db.execute("PRAGMA table_info(import_batches)").fetchall()
        }
        if "resolved_fingerprint" not in import_columns:
            db.execute("ALTER TABLE import_batches ADD COLUMN resolved_fingerprint TEXT")
            db.execute(
                """
                UPDATE import_batches
                SET resolved_fingerprint = fingerprint
                WHERE resolved_fingerprint IS NULL
                """
            )
        db.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS import_batches_resolved_idx
            ON import_batches (resolved_fingerprint)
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
    if amount > Decimal(MAX_AMOUNT_CENTS) / 100:
        raise ValueError("Amount exceeds the maximum supported ledger value.")
    cents = int(amount * 100)
    return cents


def cents_to_money(cents):
    return round(cents / 100, 2)


def _validate_text(value, label, maximum):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > maximum:
        raise ValueError(f"{label} must contain between 1 and {maximum} characters.")
    return value.strip()


def _validate_date(value):
    if value is None or value == "":
        return date.today().isoformat()
    if not isinstance(value, str):
        raise ValueError("Date must use YYYY-MM-DD format.")
    try:
        parsed_date = date.fromisoformat(value)
    except ValueError:
        raise ValueError("Date must use YYYY-MM-DD format.") from None
    if parsed_date.isoformat() != value:
        raise ValueError("Date must use YYYY-MM-DD format.")
    return value


def _prepare_transaction(data):
    if not isinstance(data, dict):
        raise ValueError("Transaction must be a JSON object.")
    allowed_fields = {
        "merchant", "category", "kind", "amount", "status", "description", "date"
    }
    if set(data) - allowed_fields:
        raise ValueError("Transaction contains unsupported fields.")

    merchant = _validate_text(data.get("merchant"), "Merchant", 120)
    category = _validate_text(data.get("category"), "Category", 60).lower().replace(" ", "_")
    kind = data.get("kind") or "expense"
    status = data.get("status") or "posted"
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
    return transaction


def create_transaction(data, database_path=DATABASE_PATH):
    transaction = _prepare_transaction(data)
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
        _record_transaction_event(
            db, transaction["id"], "created", None, transaction["status"],
            "Transaction added to the ledger.",
        )
        db.commit()
    return transaction


def import_transactions(records, database_path=DATABASE_PATH):
    if not isinstance(records, list) or not records:
        raise ValueError("CSV file must contain at least one transaction.")
    if len(records) > 500:
        raise ValueError("A single import can contain at most 500 transactions.")

    transactions = []
    for row_number, record in enumerate(records, start=2):
        try:
            transactions.append(_prepare_transaction(record))
        except ValueError as error:
            raise ValueError(f"CSV row {row_number}: {error}") from None
    canonical_rows = []
    resolved_rows = []
    for record, transaction in zip(records, transactions):
        canonical_record = {
            "merchant": transaction["merchant"],
            "category": transaction["category"],
            "kind": transaction["kind"],
            "amountCents": money_to_cents(transaction["amount"]),
            "status": transaction["status"],
            "date": transaction["date"] if record.get("date") else None,
            "description": transaction["description"],
        }
        canonical_rows.append(json.dumps(canonical_record, sort_keys=True, separators=(",", ":")))
        resolved_record = {**canonical_record, "date": transaction["date"]}
        resolved_rows.append(json.dumps(resolved_record, sort_keys=True, separators=(",", ":")))
    canonical_rows.sort()
    resolved_rows.sort()
    fingerprint = hashlib.sha256("\n".join(canonical_rows).encode("utf-8")).hexdigest()
    resolved_fingerprint = hashlib.sha256("\n".join(resolved_rows).encode("utf-8")).hexdigest()
    timestamp = datetime.now(timezone.utc).isoformat()
    with closing(connect(database_path)) as db:
        try:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute(
                """
                SELECT imported_count FROM import_batches
                WHERE fingerprint = ? OR resolved_fingerprint = ?
                LIMIT 1
                """,
                (fingerprint, resolved_fingerprint),
            ).fetchone()
            if previous:
                db.rollback()
                return {
                    "imported": 0,
                    "duplicateImport": True,
                    "previouslyImported": previous["imported_count"],
                }
            for transaction in transactions:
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
                        timestamp,
                    ),
                )
                _record_transaction_event(
                    db, transaction["id"], "imported", None, transaction["status"],
                    "Transaction imported from a CSV file.",
                )
            db.execute(
                """
                INSERT INTO import_batches
                    (fingerprint, resolved_fingerprint, imported_count, imported_at)
                VALUES (?, ?, ?, ?)
                """,
                (fingerprint, resolved_fingerprint, len(transactions), timestamp),
            )
            db.commit()
        except sqlite3.Error:
            db.rollback()
            raise
    return {"imported": len(transactions), "duplicateImport": False}


def export_transactions(database_path=DATABASE_PATH):
    with closing(connect(database_path)) as db:
        rows = db.execute(
            """
            SELECT merchant, category, kind, amount_cents, status, occurred_on, description
            FROM transactions
            ORDER BY occurred_on DESC, created_at DESC
            """
        ).fetchall()
    return [
        {
            "merchant": row["merchant"],
            "category": row["category"],
            "kind": row["kind"],
            "amount": f"{row['amount_cents'] / 100:.2f}",
            "status": row["status"],
            "date": row["occurred_on"],
            "description": row["description"],
        }
        for row in rows
    ]


def list_transactions(limit=50, category=None, status=None, database_path=DATABASE_PATH):
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
        raise ValueError("limit must be an integer from 1 to 100.")
    if category is not None and not isinstance(category, str):
        raise ValueError("Category must be a string.")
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


def _record_transaction_event(db, transaction_id, event_type, previous_status, new_status, details):
    db.execute(
        """
        INSERT INTO transaction_events
            (id, transaction_id, event_type, previous_status, new_status, details, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            str(uuid.uuid4()),
            transaction_id,
            event_type,
            previous_status,
            new_status,
            details,
            datetime.now(timezone.utc).isoformat(),
        ),
    )


def post_pending_transaction(transaction_id, database_path=DATABASE_PATH):
    with closing(connect(database_path)) as db:
        db.execute("BEGIN IMMEDIATE")
        transaction = db.execute(
            "SELECT id, status, occurred_on FROM transactions WHERE id = ?",
            (transaction_id,),
        ).fetchone()
        if not transaction:
            db.rollback()
            raise TransactionNotFoundError("Transaction not found.")
        if transaction["status"] != "pending":
            db.rollback()
            raise TransactionStateConflictError("Only pending transactions can be marked posted.")
        if transaction["occurred_on"] > date.today().isoformat():
            db.rollback()
            raise TransactionStateConflictError("A future-dated transaction cannot be marked posted.")
        db.execute(
            "UPDATE transactions SET status = 'posted' WHERE id = ? AND status = 'pending'",
            (transaction_id,),
        )
        _record_transaction_event(
            db, transaction_id, "posted", "pending", "posted",
            "Marked posted by a user; no payment was initiated.",
        )
        db.commit()
        row = db.execute(
            """
            SELECT id, merchant, category, kind, amount_cents, status, description, occurred_on
            FROM transactions WHERE id = ?
            """,
            (transaction_id,),
        ).fetchone()
    return transaction_from_row(row)


def list_transaction_events(transaction_id, database_path=DATABASE_PATH):
    with closing(connect(database_path)) as db:
        exists = db.execute(
            "SELECT 1 FROM transactions WHERE id = ?", (transaction_id,)
        ).fetchone()
        if not exists:
            raise TransactionNotFoundError("Transaction not found.")
        events = db.execute(
            """
            SELECT event_type, previous_status, new_status, details, created_at
            FROM transaction_events WHERE transaction_id = ?
            ORDER BY created_at, rowid
            """,
            (transaction_id,),
        ).fetchall()
    return [dict(event) for event in events]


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
    first_month = date.today().replace(day=1)
    trend_start = first_month.replace(day=1)
    for _ in range(5):
        trend_start = (trend_start - timedelta(days=1)).replace(day=1)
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
        trend_rows = db.execute(
            """
            SELECT substr(occurred_on, 1, 7) AS month,
                   COALESCE(SUM(CASE WHEN kind = 'income' THEN amount_cents ELSE 0 END), 0) AS income,
                   COALESCE(SUM(CASE WHEN kind = 'expense' THEN amount_cents ELSE 0 END), 0) AS expenses
            FROM transactions
            WHERE status = 'posted' AND occurred_on >= ?
            GROUP BY substr(occurred_on, 1, 7)
            """,
            (trend_start.isoformat(),),
        ).fetchall()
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
    trend_by_month = {row["month"]: row for row in trend_rows}
    monthly_trend = []
    trend_month = trend_start
    for _ in range(6):
        month_key = trend_month.strftime("%Y-%m")
        row = trend_by_month.get(month_key)
        monthly_trend.append(
            {
                "month": month_key,
                "income": cents_to_money(row["income"]) if row else 0,
                "expenses": cents_to_money(row["expenses"]) if row else 0,
            }
        )
        trend_month = (trend_month.replace(day=28) + timedelta(days=4)).replace(day=1)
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
        "monthlyTrend": monthly_trend,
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
