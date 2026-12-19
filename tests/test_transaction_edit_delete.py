import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

import finance
from app import handle_request


class TransactionEditDeleteTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temporary_directory.name) / "finance.sqlite3"
        finance.initialize_database(self.database_path)

    def tearDown(self):
        self.temporary_directory.cleanup()

    def request(self, method, path, body=None):
        return handle_request(
            method, path, body, self.database_path, "http://localhost:8000"
        )

    def add(self, **overrides):
        record = {
            "merchant": "Cloudhost",
            "category": "software",
            "kind": "expense",
            "amount": "100.00",
            "status": "posted",
            "date": date.today().isoformat(),
            "description": "Hosting",
        }
        record.update(overrides)
        return finance.create_transaction(record, self.database_path)

    def test_partial_update_records_changed_fields(self):
        transaction = self.add()
        status, response, _ = self.request(
            "PATCH",
            f"/api/transactions/{transaction['id']}",
            {"amount": "120.50", "category": "Cloud Services"},
        )
        self.assertEqual(status, 200)
        updated = response["transaction"]
        self.assertEqual(updated["amount"], 120.50)
        self.assertEqual(updated["category"], "cloud_services")
        self.assertEqual(updated["merchant"], "Cloudhost")
        events = finance.list_transaction_events(transaction["id"], self.database_path)
        self.assertEqual(events[-1]["event_type"], "updated")
        self.assertIn("amount", events[-1]["details"])
        self.assertIn("category", events[-1]["details"])

    def test_noop_update_adds_no_event(self):
        transaction = self.add()
        before = finance.list_transaction_events(transaction["id"], self.database_path)
        result = finance.update_transaction(
            transaction["id"], {"amount": "100.00"}, self.database_path
        )
        self.assertEqual(result["amount"], 100.00)
        after = finance.list_transaction_events(transaction["id"], self.database_path)
        self.assertEqual(len(after), len(before))

    def test_update_validation_and_missing_transaction(self):
        transaction = self.add()
        status, response, _ = self.request(
            "PATCH", f"/api/transactions/{transaction['id']}", {"owner": "x"}
        )
        self.assertEqual(status, 400)
        status, _, _ = self.request(
            "PATCH", f"/api/transactions/{transaction['id']}", {}
        )
        self.assertEqual(status, 400)
        future = (date.today() + timedelta(days=1)).isoformat()
        status, _, _ = self.request(
            "PATCH", f"/api/transactions/{transaction['id']}", {"date": future}
        )
        self.assertEqual(status, 400)
        missing = "00000000-0000-0000-0000-000000000000"
        status, _, _ = self.request("PATCH", f"/api/transactions/{missing}", {"amount": 1})
        self.assertEqual(status, 404)
        status, _, _ = self.request("GET", f"/api/transactions/{missing}")
        self.assertEqual(status, 404)

    def test_get_and_delete_transaction(self):
        transaction = self.add()
        status, response, _ = self.request("GET", f"/api/transactions/{transaction['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(response["transaction"]["merchant"], "Cloudhost")
        status, response, _ = self.request(
            "DELETE", f"/api/transactions/{transaction['id']}"
        )
        self.assertEqual(status, 200)
        self.assertTrue(response["deleted"])
        self.assertEqual(response["transaction"]["id"], transaction["id"])
        status, _, _ = self.request("GET", f"/api/transactions/{transaction['id']}")
        self.assertEqual(status, 404)
        status, _, _ = self.request(
            "DELETE", f"/api/transactions/{transaction['id']}"
        )
        self.assertEqual(status, 404)
        with sqlite3.connect(self.database_path) as db:
            remaining = db.execute(
                "SELECT COUNT(*) FROM transaction_events WHERE transaction_id = ?",
                (transaction["id"],),
            ).fetchone()[0]
        self.assertEqual(remaining, 0)

    def test_legacy_events_table_is_migrated(self):
        legacy_path = Path(self.temporary_directory.name) / "legacy.sqlite3"
        with sqlite3.connect(legacy_path) as db:
            db.executescript(
                """
                CREATE TABLE settings (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    account_name TEXT NOT NULL,
                    opening_balance_cents INTEGER NOT NULL DEFAULT 0,
                    currency TEXT NOT NULL DEFAULT 'USD'
                );
                CREATE TABLE transactions (
                    id TEXT PRIMARY KEY, merchant TEXT NOT NULL, category TEXT NOT NULL,
                    kind TEXT NOT NULL, amount_cents INTEGER NOT NULL,
                    status TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
                    occurred_on TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE transaction_events (
                    id TEXT PRIMARY KEY,
                    transaction_id TEXT NOT NULL REFERENCES transactions(id),
                    event_type TEXT NOT NULL CHECK (
                        event_type IN ('created', 'imported', 'posted')
                    ),
                    previous_status TEXT, new_status TEXT NOT NULL,
                    details TEXT NOT NULL, created_at TEXT NOT NULL
                );
                """
            )
        finance.initialize_database(legacy_path)
        transaction = finance.create_transaction(
            {
                "merchant": "Cloudhost",
                "category": "software",
                "amount": "10.00",
                "date": date.today().isoformat(),
            },
            legacy_path,
        )
        finance.update_transaction(
            transaction["id"], {"amount": "12.00"}, legacy_path
        )
        events = finance.list_transaction_events(transaction["id"], legacy_path)
        self.assertEqual(events[-1]["event_type"], "updated")


if __name__ == "__main__":
    unittest.main()
