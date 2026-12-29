"""SQLite storage and plain, explainable finance-analysis agents."""

import calendar
import hashlib
import json
import re
import sqlite3
import uuid
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path


DATABASE_PATH = Path(__file__).parent / "data" / "finance.sqlite3"
LARGE_EXPENSE_CENTS = 100_000
MAX_AMOUNT_CENTS = 9_000_000_000_000_000_000
DEFAULT_SETTINGS = {
    "accountName": "Operating account",
    "currency": "USD",
    "largeExpenseThreshold": 1000,
    "budgetWatchPercent": 80,
    "categoryDriftPercent": 50,
    "recurringMinimumOccurrences": 3,
}


class TransactionNotFoundError(Exception):
    pass


class TransactionStateConflictError(Exception):
    pass


class BudgetAlertNotFoundError(Exception):
    pass


class BudgetAlertStateConflictError(Exception):
    pass


_UNSET = object()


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
                currency TEXT NOT NULL DEFAULT 'USD',
                large_expense_cents INTEGER NOT NULL DEFAULT 100000,
                budget_watch_percent REAL NOT NULL DEFAULT 80,
                category_drift_percent REAL NOT NULL DEFAULT 50,
                recurring_minimum_occurrences INTEGER NOT NULL DEFAULT 3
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
                warn_percent REAL,
                alert_percent REAL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS budget_alerts (
                id TEXT PRIMARY KEY,
                category TEXT NOT NULL,
                month TEXT NOT NULL,
                level TEXT NOT NULL CHECK (level IN ('warning', 'critical')),
                threshold_percent REAL NOT NULL,
                status TEXT NOT NULL CHECK (
                    status IN ('active', 'acknowledged', 'resolved')
                ),
                spent_cents INTEGER NOT NULL,
                pending_cents INTEGER NOT NULL DEFAULT 0,
                limit_cents INTEGER NOT NULL,
                first_triggered_at TEXT NOT NULL,
                last_evaluated_at TEXT NOT NULL,
                acknowledged_at TEXT,
                resolved_at TEXT,
                UNIQUE (category, month, level)
            );
            CREATE INDEX IF NOT EXISTS budget_alerts_month_idx
                ON budget_alerts (month, status);

            CREATE TABLE IF NOT EXISTS import_batches (
                fingerprint TEXT PRIMARY KEY,
                resolved_fingerprint TEXT NOT NULL UNIQUE,
                imported_count INTEGER NOT NULL,
                imported_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS transaction_events (
                id TEXT PRIMARY KEY,
                transaction_id TEXT NOT NULL REFERENCES transactions(id),
                event_type TEXT NOT NULL CHECK (event_type IN ('created', 'imported', 'posted', 'updated')),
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
        settings_columns = {
            row["name"] for row in db.execute("PRAGMA table_info(settings)").fetchall()
        }
        for column, definition in {
            "large_expense_cents": "INTEGER NOT NULL DEFAULT 100000",
            "budget_watch_percent": "REAL NOT NULL DEFAULT 80",
            "category_drift_percent": "REAL NOT NULL DEFAULT 50",
            "recurring_minimum_occurrences": "INTEGER NOT NULL DEFAULT 3",
        }.items():
            if column not in settings_columns:
                db.execute(f"ALTER TABLE settings ADD COLUMN {column} {definition}")
        budget_columns = {
            row["name"] for row in db.execute("PRAGMA table_info(budgets)").fetchall()
        }
        for column in ("warn_percent", "alert_percent"):
            if column not in budget_columns:
                db.execute(f"ALTER TABLE budgets ADD COLUMN {column} REAL")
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
        events_schema = db.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'transaction_events'"
        ).fetchone()
        if events_schema and "'updated'" not in events_schema["sql"]:
            db.executescript(
                """
                CREATE TABLE transaction_events_migrated (
                    id TEXT PRIMARY KEY,
                    transaction_id TEXT NOT NULL REFERENCES transactions(id),
                    event_type TEXT NOT NULL CHECK (
                        event_type IN ('created', 'imported', 'posted', 'updated')
                    ),
                    previous_status TEXT,
                    new_status TEXT NOT NULL CHECK (new_status IN ('posted', 'pending')),
                    details TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                INSERT INTO transaction_events_migrated
                    (id, transaction_id, event_type, previous_status, new_status, details, created_at)
                SELECT id, transaction_id, event_type, previous_status, new_status, details, created_at
                FROM transaction_events;
                DROP TABLE transaction_events;
                ALTER TABLE transaction_events_migrated RENAME TO transaction_events;
                CREATE INDEX transaction_events_transaction_idx
                    ON transaction_events (transaction_id, created_at);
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


def _settings_from_row(row):
    if row is None:
        return dict(DEFAULT_SETTINGS)
    return {
        "accountName": row["account_name"],
        "currency": row["currency"],
        "largeExpenseThreshold": cents_to_money(row["large_expense_cents"]),
        "budgetWatchPercent": row["budget_watch_percent"],
        "categoryDriftPercent": row["category_drift_percent"],
        "recurringMinimumOccurrences": row["recurring_minimum_occurrences"],
    }


def get_settings(database_path=DATABASE_PATH):
    initialize_database(database_path)
    with closing(connect(database_path)) as db:
        row = db.execute("SELECT * FROM settings WHERE id = 1").fetchone()
    return _settings_from_row(row)


def _validate_percent(value, label, maximum=1000):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a number.")
    value = float(value)
    if not 0 < value <= maximum:
        raise ValueError(f"{label} must be greater than 0 and at most {maximum}.")
    return value


def update_settings(data, database_path=DATABASE_PATH):
    if not isinstance(data, dict) or not data:
        raise ValueError("Settings must be a non-empty JSON object.")
    allowed = set(DEFAULT_SETTINGS)
    if set(data) - allowed:
        raise ValueError("Settings contain unsupported fields.")
    current = get_settings(database_path)
    merged = {**current, **data}
    account_name = _validate_text(merged["accountName"], "Account name", 80)
    currency = merged["currency"]
    if not isinstance(currency, str) or not re.fullmatch(r"[A-Za-z]{3}", currency.strip()):
        raise ValueError("Currency must be a three-letter ISO 4217 code.")
    large_expense_cents = money_to_cents(merged["largeExpenseThreshold"])
    budget_watch = _validate_percent(merged["budgetWatchPercent"], "Budget watch percent", 100)
    category_drift = _validate_percent(
        merged["categoryDriftPercent"], "Category drift percent"
    )
    recurring = merged["recurringMinimumOccurrences"]
    if isinstance(recurring, bool) or not isinstance(recurring, int) or not 2 <= recurring <= 24:
        raise ValueError("Recurring minimum occurrences must be an integer from 2 to 24.")
    with closing(connect(database_path)) as db:
        db.execute(
            """
            UPDATE settings
            SET account_name = ?, currency = ?, large_expense_cents = ?,
                budget_watch_percent = ?, category_drift_percent = ?,
                recurring_minimum_occurrences = ?
            WHERE id = 1
            """,
            (
                account_name,
                currency.strip().upper(),
                large_expense_cents,
                budget_watch,
                category_drift,
                recurring,
            ),
        )
        db.commit()
    return get_settings(database_path)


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


def _validate_date_filter(value, label):
    """Return a strict YYYY-MM-DD filter bound, or None when unset."""
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError(f"{label} must use YYYY-MM-DD format.")
    try:
        parsed_date = date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{label} must use YYYY-MM-DD format.") from None
    if parsed_date.isoformat() != value:
        raise ValueError(f"{label} must use YYYY-MM-DD format.")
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


def export_transactions(database_path=DATABASE_PATH, date_from=None, date_to=None):
    where, parameters = _transaction_filters(date_from=date_from, date_to=date_to)
    with closing(connect(database_path)) as db:
        rows = db.execute(
            f"""
            SELECT merchant, category, kind, amount_cents, status, occurred_on, description
            FROM transactions {where}
            ORDER BY occurred_on DESC, created_at DESC
            """,
            parameters,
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


def _transaction_filters(category=None, status=None, kind=None, search=None,
                         date_from=None, date_to=None):
    if category is not None and not isinstance(category, str):
        raise ValueError("Category must be a string.")
    if status is not None and status not in ("posted", "pending"):
        raise ValueError("Status must be posted or pending.")
    if kind is not None and kind not in ("expense", "income"):
        raise ValueError("Type must be expense or income.")
    if search is not None and (not isinstance(search, str) or len(search) > 120):
        raise ValueError("Search must be a string of at most 120 characters.")
    date_from = _validate_date_filter(date_from, "from")
    date_to = _validate_date_filter(date_to, "to")
    if date_from and date_to and date_from > date_to:
        raise ValueError("from must be on or before to.")
    conditions, parameters = [], []
    if category:
        conditions.append("category = ?")
        parameters.append(category.strip().lower().replace(" ", "_"))
    if status:
        conditions.append("status = ?")
        parameters.append(status)
    if kind:
        conditions.append("kind = ?")
        parameters.append(kind)
    if date_from:
        conditions.append("occurred_on >= ?")
        parameters.append(date_from)
    if date_to:
        conditions.append("occurred_on <= ?")
        parameters.append(date_to)
    if search and search.strip():
        escaped = search.strip().lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
        conditions.append(
            "(lower(merchant) LIKE ? ESCAPE '\\' OR lower(category) LIKE ? ESCAPE '\\' "
            "OR lower(description) LIKE ? ESCAPE '\\')"
        )
        parameters.extend([pattern, pattern, pattern])
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    return where, parameters


def list_transactions(limit=50, category=None, status=None, database_path=DATABASE_PATH,
                      offset=0, kind=None, search=None, date_from=None, date_to=None):
    return search_transactions(
        limit=limit, offset=offset, category=category, status=status,
        kind=kind, search=search, date_from=date_from, date_to=date_to,
        database_path=database_path,
    )["transactions"]


def search_transactions(limit=50, offset=0, category=None, status=None, kind=None,
                        search=None, date_from=None, date_to=None,
                        database_path=DATABASE_PATH):
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
        raise ValueError("limit must be an integer from 1 to 100.")
    if not isinstance(offset, int) or isinstance(offset, bool) or not 0 <= offset <= 1_000_000:
        raise ValueError("offset must be an integer from 0 to 1000000.")
    where, parameters = _transaction_filters(
        category, status, kind, search, date_from, date_to
    )
    with closing(connect(database_path)) as db:
        total = db.execute(
            f"SELECT COUNT(*) AS count FROM transactions {where}", parameters
        ).fetchone()["count"]
        rows = db.execute(
            f"""
            SELECT id, merchant, category, kind, amount_cents, status, description, occurred_on
            FROM transactions {where}
            ORDER BY occurred_on DESC, created_at DESC, id DESC LIMIT ? OFFSET ?
            """,
            (*parameters, limit, offset),
        ).fetchall()
    next_offset = offset + len(rows)
    return {
        "transactions": [transaction_from_row(row) for row in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
        "nextOffset": next_offset if next_offset < total else None,
    }


def category_summary(date_from=None, date_to=None, kind=None, status="posted",
                     database_path=DATABASE_PATH):
    """Totals per category and kind, optionally within an inclusive date range.

    Defaults to posted transactions so pending items do not distort spend
    reports; pass status="pending" for pending only, or status=None for both.
    Rows are sorted by kind, then total descending. ``sharePercent`` is the
    category's share of its kind's total in the selected range.
    """
    where, parameters = _transaction_filters(
        status=status, kind=kind, date_from=date_from, date_to=date_to
    )
    with closing(connect(database_path)) as db:
        rows = db.execute(
            f"""
            SELECT category, kind, COUNT(*) AS count,
                   COALESCE(SUM(amount_cents), 0) AS total_cents
            FROM transactions {where}
            GROUP BY category, kind
            ORDER BY kind ASC, total_cents DESC, category ASC
            """,
            parameters,
        ).fetchall()
    kind_totals = {}
    for row in rows:
        kind_totals[row["kind"]] = kind_totals.get(row["kind"], 0) + row["total_cents"]
    categories = []
    for row in rows:
        total_cents = row["total_cents"]
        kind_total = kind_totals[row["kind"]]
        categories.append(
            {
                "category": row["category"],
                "kind": row["kind"],
                "total": cents_to_money(total_cents),
                "count": row["count"],
                "average": cents_to_money(round(total_cents / row["count"])),
                "sharePercent": round(total_cents * 100 / kind_total, 1) if kind_total else 0,
            }
        )
    return {
        "from": _validate_date_filter(date_from, "from"),
        "to": _validate_date_filter(date_to, "to"),
        "kind": kind,
        "status": status,
        "categories": categories,
        "totals": {
            kind_name: cents_to_money(kind_totals.get(kind_name, 0))
            for kind_name in ("expense", "income")
            if kind is None or kind == kind_name
        },
        "transactionCount": sum(row["count"] for row in rows),
    }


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


_TRANSACTION_COLUMNS = (
    "id, merchant, category, kind, amount_cents, status, description, occurred_on"
)


def get_transaction(transaction_id, database_path=DATABASE_PATH):
    with closing(connect(database_path)) as db:
        row = db.execute(
            f"SELECT {_TRANSACTION_COLUMNS} FROM transactions WHERE id = ?",
            (transaction_id,),
        ).fetchone()
    if not row:
        raise TransactionNotFoundError("Transaction not found.")
    return transaction_from_row(row)


def update_transaction(transaction_id, data, database_path=DATABASE_PATH):
    """Apply a partial update, recording changed fields in the audit trail."""
    if not isinstance(data, dict) or not data:
        raise ValueError("Provide at least one transaction field to update.")
    editable = {"merchant", "category", "kind", "amount", "status", "description", "date"}
    if set(data) - editable:
        raise ValueError("Transaction contains unsupported fields.")
    with closing(connect(database_path)) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            f"SELECT {_TRANSACTION_COLUMNS} FROM transactions WHERE id = ?",
            (transaction_id,),
        ).fetchone()
        if not row:
            db.rollback()
            raise TransactionNotFoundError("Transaction not found.")
        existing = transaction_from_row(row)
        merged = {key: existing[key] for key in editable}
        merged.update(data)
        prepared = _prepare_transaction(merged)
        changed = [
            field for field in sorted(editable) if prepared[field] != existing[field]
        ]
        if not changed:
            db.rollback()
            return existing
        db.execute(
            """
            UPDATE transactions
            SET merchant = ?, category = ?, kind = ?, amount_cents = ?,
                status = ?, description = ?, occurred_on = ?
            WHERE id = ?
            """,
            (
                prepared["merchant"],
                prepared["category"],
                prepared["kind"],
                money_to_cents(prepared["amount"]),
                prepared["status"],
                prepared["description"],
                prepared["date"],
                transaction_id,
            ),
        )
        _record_transaction_event(
            db, transaction_id, "updated", existing["status"], prepared["status"],
            "Updated fields: " + ", ".join(changed) + ".",
        )
        db.commit()
    return {**prepared, "id": transaction_id}


def delete_transaction(transaction_id, database_path=DATABASE_PATH):
    """Remove a transaction and its audit events; returns the removed record."""
    with closing(connect(database_path)) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            f"SELECT {_TRANSACTION_COLUMNS} FROM transactions WHERE id = ?",
            (transaction_id,),
        ).fetchone()
        if not row:
            db.rollback()
            raise TransactionNotFoundError("Transaction not found.")
        removed = transaction_from_row(row)
        db.execute(
            "DELETE FROM transaction_events WHERE transaction_id = ?", (transaction_id,)
        )
        db.execute("DELETE FROM transactions WHERE id = ?", (transaction_id,))
        db.commit()
    return removed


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


def _budget_from_row(row, settings):
    """Budget dict with effective thresholds (custom value or the default)."""
    return {
        "category": row["category"],
        "limit": cents_to_money(row["limit_cents"]),
        "warnPercent": (
            row["warn_percent"]
            if row["warn_percent"] is not None
            else settings["budgetWatchPercent"]
        ),
        "alertPercent": (
            row["alert_percent"] if row["alert_percent"] is not None else 100.0
        ),
        "customThresholds": (
            row["warn_percent"] is not None or row["alert_percent"] is not None
        ),
    }


def list_budgets(database_path=DATABASE_PATH):
    settings = get_settings(database_path)
    with closing(connect(database_path)) as db:
        rows = db.execute(
            "SELECT category, limit_cents, warn_percent, alert_percent "
            "FROM budgets ORDER BY category"
        ).fetchall()
    return [_budget_from_row(row, settings) for row in rows]


def upsert_budget(category, amount, database_path=DATABASE_PATH,
                  warn_percent=_UNSET, alert_percent=_UNSET):
    """Create or update a monthly category budget.

    ``warn_percent``/``alert_percent`` set per-category alert thresholds.
    Omit one to keep its current value, pass ``None`` to clear it back to the
    default (the ``budgetWatchPercent`` setting for warnings, 100% for
    critical alerts). The warning threshold must stay below the alert one.
    """
    category = _validate_text(category, "Category", 60).lower().replace(" ", "_")
    limit_cents = money_to_cents(amount)
    initialize_database(database_path)
    settings = get_settings(database_path)
    with closing(connect(database_path)) as db:
        existing = db.execute(
            "SELECT warn_percent, alert_percent FROM budgets WHERE category = ?",
            (category,),
        ).fetchone()

        def resolve(value, column, label):
            if value is _UNSET:
                return existing[column] if existing else None
            if value is None:
                return None
            return _validate_percent(value, label)

        warn = resolve(warn_percent, "warn_percent", "Warn percent")
        alert = resolve(alert_percent, "alert_percent", "Alert percent")
        effective_warn = warn if warn is not None else settings["budgetWatchPercent"]
        effective_alert = alert if alert is not None else 100.0
        if effective_warn >= effective_alert:
            raise ValueError(
                "Warn percent must be below alert percent "
                f"({effective_warn:g}% is not below {effective_alert:g}%)."
            )
        db.execute(
            """
            INSERT INTO budgets
                (category, limit_cents, warn_percent, alert_percent, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(category) DO UPDATE SET
                limit_cents = excluded.limit_cents,
                warn_percent = excluded.warn_percent,
                alert_percent = excluded.alert_percent,
                updated_at = excluded.updated_at
            """,
            (
                category, limit_cents, warn, alert,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        db.commit()
        row = db.execute(
            "SELECT category, limit_cents, warn_percent, alert_percent "
            "FROM budgets WHERE category = ?",
            (category,),
        ).fetchone()
    return _budget_from_row(row, settings)


def _validate_month(value):
    """Return a strict YYYY-MM month, defaulting to the current month."""
    if value is None or value == "":
        return date.today().strftime("%Y-%m")
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}", value):
        raise ValueError("Month must use YYYY-MM format.")
    year, month = int(value[:4]), int(value[5:7])
    if not 1 <= month <= 12 or not 1970 <= year <= 9999:
        raise ValueError("Month must use YYYY-MM format with a month from 01 to 12.")
    return value


def _alert_from_row(row, currency):
    utilization = round(row["spent_cents"] * 100 / row["limit_cents"], 1)
    return {
        "id": row["id"],
        "category": row["category"],
        "month": row["month"],
        "level": row["level"],
        "status": row["status"],
        "thresholdPercent": row["threshold_percent"],
        "spent": cents_to_money(row["spent_cents"]),
        "pending": cents_to_money(row["pending_cents"]),
        "limit": cents_to_money(row["limit_cents"]),
        "remaining": cents_to_money(row["limit_cents"] - row["spent_cents"]),
        "overBy": cents_to_money(max(0, row["spent_cents"] - row["limit_cents"])),
        "utilizationPercent": utilization,
        "currency": currency,
        "message": (
            f"{row['category']} has used {utilization:g}% of its "
            f"{row['month']} budget "
            f"({cents_to_money(row['spent_cents']):,.2f} of "
            f"{cents_to_money(row['limit_cents']):,.2f} {currency})."
        ),
        "firstTriggeredAt": row["first_triggered_at"],
        "lastEvaluatedAt": row["last_evaluated_at"],
        "acknowledgedAt": row["acknowledged_at"],
        "resolvedAt": row["resolved_at"],
    }


def _alert_summary(alerts):
    open_alerts = [alert for alert in alerts if alert["status"] != "resolved"]
    return {
        "active": sum(1 for alert in alerts if alert["status"] == "active"),
        "acknowledged": sum(
            1 for alert in alerts if alert["status"] == "acknowledged"
        ),
        "resolved": sum(1 for alert in alerts if alert["status"] == "resolved"),
        "warning": sum(1 for alert in open_alerts if alert["level"] == "warning"),
        "critical": sum(1 for alert in open_alerts if alert["level"] == "critical"),
    }


def evaluate_budget_alerts(month=None, database_path=DATABASE_PATH):
    """Evaluate every budget for one month and persist threshold alerts.

    Posted expense spend decides whether a threshold is crossed; pending
    spend is reported on the alert but never triggers one. Each category,
    month and level keeps a single alert row: re-evaluating refreshes the
    figures instead of duplicating alerts, an acknowledged alert stays
    acknowledged while it still applies, and an alert resolves itself once
    spend falls back below its threshold (for example after an edit or
    delete). Returns all alerts for the month, critical first.
    """
    month = _validate_month(month)
    initialize_database(database_path)
    settings = get_settings(database_path)
    now = datetime.now(timezone.utc).isoformat()
    with closing(connect(database_path)) as db:
        budgets = db.execute(
            """
            SELECT budgets.category, budgets.limit_cents,
                   budgets.warn_percent, budgets.alert_percent,
                   COALESCE(posted.spent_cents, 0) AS spent_cents,
                   COALESCE(pending.spent_cents, 0) AS pending_cents
            FROM budgets
            LEFT JOIN (
                SELECT category, SUM(amount_cents) AS spent_cents
                FROM transactions
                WHERE status = 'posted' AND kind = 'expense'
                  AND substr(occurred_on, 1, 7) = ?
                GROUP BY category
            ) AS posted ON posted.category = budgets.category
            LEFT JOIN (
                SELECT category, SUM(amount_cents) AS spent_cents
                FROM transactions
                WHERE status = 'pending' AND kind = 'expense'
                  AND substr(occurred_on, 1, 7) = ?
                GROUP BY category
            ) AS pending ON pending.category = budgets.category
            ORDER BY budgets.category
            """,
            (month, month),
        ).fetchall()
        for budget in budgets:
            thresholds = (
                (
                    "warning",
                    budget["warn_percent"]
                    if budget["warn_percent"] is not None
                    else settings["budgetWatchPercent"],
                ),
                (
                    "critical",
                    budget["alert_percent"]
                    if budget["alert_percent"] is not None
                    else 100.0,
                ),
            )
            utilization = budget["spent_cents"] * 100 / budget["limit_cents"]
            for level, threshold in thresholds:
                existing = db.execute(
                    "SELECT id, status FROM budget_alerts "
                    "WHERE category = ? AND month = ? AND level = ?",
                    (budget["category"], month, level),
                ).fetchone()
                if utilization >= threshold:
                    if existing is None:
                        db.execute(
                            """
                            INSERT INTO budget_alerts (
                                id, category, month, level, threshold_percent,
                                status, spent_cents, pending_cents, limit_cents,
                                first_triggered_at, last_evaluated_at
                            ) VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?)
                            """,
                            (
                                str(uuid.uuid4()), budget["category"], month,
                                level, threshold, budget["spent_cents"],
                                budget["pending_cents"], budget["limit_cents"],
                                now, now,
                            ),
                        )
                    else:
                        # A resolved alert that crosses again reopens; an
                        # acknowledged one keeps its acknowledgement.
                        reopened = existing["status"] == "resolved"
                        db.execute(
                            """
                            UPDATE budget_alerts SET
                                threshold_percent = ?, spent_cents = ?,
                                pending_cents = ?, limit_cents = ?,
                                last_evaluated_at = ?,
                                status = CASE WHEN ? THEN 'active' ELSE status END,
                                first_triggered_at = CASE
                                    WHEN ? THEN ? ELSE first_triggered_at END,
                                acknowledged_at = CASE
                                    WHEN ? THEN NULL ELSE acknowledged_at END,
                                resolved_at = CASE
                                    WHEN ? THEN NULL ELSE resolved_at END
                            WHERE id = ?
                            """,
                            (
                                threshold, budget["spent_cents"],
                                budget["pending_cents"], budget["limit_cents"],
                                now, reopened, reopened, now, reopened,
                                reopened, existing["id"],
                            ),
                        )
                elif existing is not None and existing["status"] != "resolved":
                    db.execute(
                        """
                        UPDATE budget_alerts SET
                            threshold_percent = ?, spent_cents = ?,
                            pending_cents = ?, limit_cents = ?,
                            last_evaluated_at = ?, status = 'resolved',
                            resolved_at = ?
                        WHERE id = ?
                        """,
                        (
                            threshold, budget["spent_cents"],
                            budget["pending_cents"], budget["limit_cents"],
                            now, now, existing["id"],
                        ),
                    )
        db.commit()
        rows = db.execute(
            "SELECT * FROM budget_alerts WHERE month = ? "
            "ORDER BY CASE level WHEN 'critical' THEN 0 ELSE 1 END, "
            "spent_cents * 1.0 / limit_cents DESC, category",
            (month,),
        ).fetchall()
    alerts = [_alert_from_row(row, settings["currency"]) for row in rows]
    return {
        "month": month,
        "evaluatedAt": now,
        "alerts": alerts,
        "summary": _alert_summary(alerts),
    }


def list_budget_alerts(month=None, status=None, level=None,
                       database_path=DATABASE_PATH):
    """Read stored alerts without re-evaluating them."""
    month = _validate_month(month)
    if status is not None and status not in ("active", "acknowledged", "resolved"):
        raise ValueError("Status must be active, acknowledged, or resolved.")
    if level is not None and level not in ("warning", "critical"):
        raise ValueError("Level must be warning or critical.")
    initialize_database(database_path)
    settings = get_settings(database_path)
    where = ["month = ?"]
    parameters = [month]
    if status is not None:
        where.append("status = ?")
        parameters.append(status)
    if level is not None:
        where.append("level = ?")
        parameters.append(level)
    with closing(connect(database_path)) as db:
        rows = db.execute(
            f"SELECT * FROM budget_alerts WHERE {' AND '.join(where)} "
            "ORDER BY CASE level WHEN 'critical' THEN 0 ELSE 1 END, "
            "spent_cents * 1.0 / limit_cents DESC, category",
            parameters,
        ).fetchall()
    alerts = [_alert_from_row(row, settings["currency"]) for row in rows]
    return {"month": month, "alerts": alerts, "summary": _alert_summary(alerts)}


def acknowledge_budget_alert(alert_id, database_path=DATABASE_PATH):
    """Mark an open alert as seen; acknowledging twice is a no-op."""
    initialize_database(database_path)
    settings = get_settings(database_path)
    now = datetime.now(timezone.utc).isoformat()
    with closing(connect(database_path)) as db:
        row = db.execute(
            "SELECT * FROM budget_alerts WHERE id = ?", (alert_id,)
        ).fetchone()
        if row is None:
            raise BudgetAlertNotFoundError("Budget alert not found.")
        if row["status"] == "resolved":
            raise BudgetAlertStateConflictError(
                "This budget alert has already resolved."
            )
        if row["status"] == "active":
            db.execute(
                "UPDATE budget_alerts SET status = 'acknowledged', "
                "acknowledged_at = ? WHERE id = ?",
                (now, alert_id),
            )
            db.commit()
            row = db.execute(
                "SELECT * FROM budget_alerts WHERE id = ?", (alert_id,)
            ).fetchone()
    return _alert_from_row(row, settings["currency"])


def _month_offset(today, offset, day):
    month_index = today.year * 12 + today.month - 1 + offset
    year, month_zero = divmod(month_index, 12)
    month = month_zero + 1
    return date(year, month, min(day, calendar.monthrange(year, month)[1]))


def seed_demo_data(database_path=DATABASE_PATH, today=None):
    """Seed a deterministic, relative-date demo ledger into an empty database."""
    today = today or date.today()
    initialize_database(database_path)
    with closing(connect(database_path)) as db:
        existing = db.execute("SELECT COUNT(*) AS count FROM transactions").fetchone()["count"]
    if existing:
        return {"seeded": False, "transactions": 0, "reason": "database is not empty"}

    def on(offset, day):
        return _month_offset(today, offset, min(day, today.day) if offset == 0 else day).isoformat()

    records = []
    for offset in (-3, -2, -1, 0):
        records.extend(
            [
                {"merchant": "Northwind Consulting", "category": "sales", "kind": "income",
                 "amount": "8500.00", "date": on(offset, 2), "description": "Monthly retainer"},
                {"merchant": "Cloudhost", "category": "software", "amount": "100.00",
                 "date": on(offset, 3), "description": "Hosting subscription"},
                {"merchant": "Metro Office", "category": "office", "amount": "180.00",
                 "date": on(offset, 6), "description": "Office supplies"},
            ]
        )
    records.extend(
        [
            {"merchant": "Cloudhost", "category": "software", "amount": "320.00",
             "date": on(0, 4), "description": "Additional production capacity"},
            {"merchant": "Office Supply Co", "category": "office", "amount": "450.00",
             "date": on(0, 5), "description": "Equipment order"},
            {"merchant": "office supply co", "category": "office", "amount": "450.00",
             "date": on(0, 5), "description": "Equipment order"},
            {"merchant": "Design Studio", "category": "services", "amount": "1450.00",
             "date": on(0, 8), "description": "Brand and dashboard design"},
            {"merchant": "Rail Travel", "category": "travel", "amount": "240.00",
             "status": "pending", "date": (today + timedelta(days=2)).isoformat(),
             "description": "Client visit"},
        ]
    )
    for record in records:
        create_transaction(record, database_path)
    for category, limit in {
        "office": "1000.00", "software": "500.00", "services": "1200.00", "travel": "600.00"
    }.items():
        upsert_budget(category, limit, database_path)
    return {"seeded": True, "transactions": len(records), "budgets": 4}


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
        utilization = round(row["spent_cents"] * 100 / row["limit_cents"], 1)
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


def _risk_agent(db, month, settings=None, today=None):
    settings = settings or DEFAULT_SETTINGS
    today = today or date.today()
    large = db.execute(
        """
        SELECT id, merchant, amount_cents, occurred_on
        FROM transactions
        WHERE status = 'posted' AND kind = 'expense'
          AND amount_cents >= ? AND substr(occurred_on, 1, 7) = ?
        ORDER BY amount_cents DESC
        """,
        (money_to_cents(settings["largeExpenseThreshold"]), month),
    ).fetchall()
    duplicates = db.execute(
        """
        SELECT a.id AS transaction_id, b.id AS matched_id, a.merchant,
               a.amount_cents, a.occurred_on
        FROM transactions AS a
        JOIN transactions AS b
          ON a.id < b.id AND lower(trim(a.merchant)) = lower(trim(b.merchant))
          AND a.amount_cents = b.amount_cents AND a.occurred_on = b.occurred_on
        WHERE a.status = 'posted' AND b.status = 'posted'
          AND a.kind = 'expense' AND b.kind = 'expense'
          AND substr(a.occurred_on, 1, 7) = ?
        """,
        (month,),
    ).fetchall()
    recurring_rows = db.execute(
        """
        SELECT lower(trim(merchant)) AS merchant_key, MIN(merchant) AS merchant,
               category, amount_cents, COUNT(*) AS occurrences,
               COUNT(DISTINCT substr(occurred_on, 1, 7)) AS months,
               MAX(occurred_on) AS last_date
        FROM transactions
        WHERE status = 'posted' AND kind = 'expense'
          AND occurred_on >= ? AND occurred_on <= ?
        GROUP BY merchant_key, category, amount_cents
        HAVING months >= ?
        ORDER BY months DESC, amount_cents DESC
        """,
        ((_month_offset(today, -5, 1)).isoformat(), today.isoformat(),
         settings["recurringMinimumOccurrences"]),
    ).fetchall()
    recurring = [
        {
            "merchant": row["merchant"],
            "category": row["category"],
            "amount": cents_to_money(row["amount_cents"]),
            "occurrences": row["occurrences"],
            "distinctMonths": row["months"],
            "lastDate": row["last_date"],
            "explanation": (
                f"Same merchant, category and amount appeared in {row['months']} "
                "different months in the last six months."
            ),
        }
        for row in recurring_rows
    ]
    current_spend = {row["category"]: row["spent_cents"] for row in _month_spend(db, month)}
    drift = []
    for category, spent_cents in sorted(current_spend.items()):
        previous = []
        for offset in (-3, -2, -1):
            previous_month = _month_offset(today, offset, 1).strftime("%Y-%m")
            rows = {row["category"]: row["spent_cents"] for row in _month_spend(db, previous_month)}
            previous.append(rows.get(category, 0))
        baseline = sum(previous) / len(previous)
        if baseline <= 0:
            continue
        change_percent = (spent_cents - baseline) * 100 / baseline
        if change_percent >= settings["categoryDriftPercent"]:
            drift.append(
                {
                    "category": category,
                    "currentSpend": cents_to_money(spent_cents),
                    "previousThreeMonthAverage": cents_to_money(round(baseline)),
                    "changePercent": round(change_percent, 1),
                    "explanation": (
                        "Current-month spend is compared with the average of the "
                        "previous three calendar months."
                    ),
                }
            )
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
        "recurringExpenses": recurring,
        "categoryDrift": drift,
    }


def _budget_agent(db, month, settings=None, today=None):
    settings = settings or DEFAULT_SETTINGS
    today = today or date.today()
    budgets = db.execute(
        """
        SELECT budgets.category, budgets.limit_cents,
               budgets.warn_percent, budgets.alert_percent,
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
        warn_percent = (
            row["warn_percent"]
            if row["warn_percent"] is not None
            else settings["budgetWatchPercent"]
        )
        alert_percent = (
            row["alert_percent"] if row["alert_percent"] is not None else 100.0
        )
        exact_utilization = row["spent_cents"] * 100 / row["limit_cents"]
        utilization = round(exact_utilization, 1)
        status = (
            "over_budget" if exact_utilization >= alert_percent
            else "watch" if exact_utilization >= warn_percent
            else "on_track"
        )
        days_in_month = calendar.monthrange(today.year, today.month)[1]
        projected_cents = round(row["spent_cents"] * days_in_month / today.day)
        projected_utilization = projected_cents * 100 / row["limit_cents"]
        results.append(
            {
                "category": row["category"],
                "budget": cents_to_money(row["limit_cents"]),
                "spent": cents_to_money(row["spent_cents"]),
                "utilizationPercent": utilization,
                "status": status,
                "remaining": cents_to_money(row["limit_cents"] - row["spent_cents"]),
                "projectedSpend": cents_to_money(projected_cents),
                "projectedUtilizationPercent": round(projected_utilization, 1),
                "warnPercent": warn_percent,
                "alertPercent": alert_percent,
                "forecastStatus": (
                    "over_budget" if projected_utilization >= alert_percent
                    else "watch" if projected_utilization >= warn_percent
                    else "on_track"
                ),
                "forecastExplanation": (
                    f"Linear projection from {today.day} elapsed day(s) "
                    f"of a {days_in_month}-day month; it is not a prediction guarantee."
                ),
            }
        )
    return results


def _report_agent(spending, risks, budgets, settings=None):
    settings = settings or DEFAULT_SETTINGS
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
                    f"{len(risks['largeExpenses'])} expense(s) at or above the configured "
                    f"{settings['currency']} {settings['largeExpenseThreshold']:,.2f} threshold "
                    "may need approval evidence."
                ),
            }
        )
    for budget in budgets:
        if budget["status"] == "on_track" and budget.get("forecastStatus") == "over_budget":
            recommendations.append(
                {
                    "priority": "medium",
                    "title": f"{budget['category']} is forecast to exceed its budget",
                    "detail": (
                        f"Linear month-end projection is {budget['projectedUtilizationPercent']}% "
                        "of the limit based on elapsed days."
                    ),
                }
            )
    for item in risks.get("categoryDrift", []):
        recommendations.append(
            {
                "priority": "medium",
                "title": f"{item['category']} spend has risen sharply",
                "detail": (
                    f"Up {item['changePercent']}% versus the previous three-month average; "
                    f"{item['explanation']}"
                ),
            }
        )
    if risks.get("recurringExpenses"):
        recommendations.append(
            {
                "priority": "low",
                "title": "Recurring expenses identified",
                "detail": (
                    f"{len(risks['recurringExpenses'])} repeated merchant/category/amount "
                    "pattern(s) were found across different months."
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
    today = date.today()
    month = today.strftime("%Y-%m")
    settings = get_settings(database_path)
    budget_alerts = evaluate_budget_alerts(month, database_path)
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
            risks = _risk_agent(db, month, settings, today)
            _record_event(
                db, run_id, "risk_analyst",
                "Checked for large expenses and same-day merchant/amount matches.", risks,
            )
            budgets = _budget_agent(db, month, settings, today)
            _record_event(
                db, run_id, "budget_analyst",
                "Compared this month's category spend with configured budgets.",
                {"budgets": budgets, "budgetAlerts": budget_alerts},
            )
            recommendations = _report_agent(spending, risks, budgets, settings)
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
                "budgetAlerts": budget_alerts,
                "recommendations": recommendations,
                "policy": settings,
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
