import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import finance
from app import a2a_request, handle_request, mcp_request


class FinanceApplicationTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temporary_directory.name) / "finance.sqlite3"
        finance.initialize_database(self.database_path)

    def tearDown(self):
        self.temporary_directory.cleanup()

    def request(self, method, path, body=None):
        return handle_request(method, path, body, self.database_path, "http://localhost:8000")

    def add_transaction(self, **overrides):
        transaction = {
            "merchant": "Office Supply Co",
            "category": "office",
            "kind": "expense",
            "amount": "125.50",
            "status": "posted",
            "date": date.today().isoformat(),
        }
        transaction.update(overrides)
        return finance.create_transaction(transaction, self.database_path)

    def test_account_balance_uses_posted_income_and_expenses_only(self):
        previous_month = (date.today() - timedelta(days=40)).isoformat()
        self.add_transaction(
            kind="income",
            merchant="Customer payment",
            amount="1000.00",
            date=previous_month,
        )
        self.add_transaction(amount="125.50")
        self.add_transaction(amount="200.00", status="pending")

        overview = finance.get_overview(self.database_path)

        self.assertEqual(overview["balance"], 874.5)
        self.assertEqual(overview["monthlyIncome"], 0)
        self.assertEqual(overview["monthlyExpenses"], 125.5)
        self.assertEqual(overview["pendingCount"], 1)

    def test_overview_exposes_budget_utilization_for_the_dashboard(self):
        self.add_transaction(amount="400")
        finance.upsert_budget("office", "500", self.database_path)

        overview = finance.get_overview(self.database_path)

        self.assertEqual(
            overview["budgetUtilization"],
            [{"category": "office", "spent": 400, "limit": 500, "utilizationPercent": 80}],
        )
        self.assertEqual(len(overview["monthlyTrend"]), 6)
        self.assertEqual(overview["monthlyTrend"][-1]["expenses"], 400)

    def test_transaction_validation_rejects_bad_amount_and_type(self):
        with self.assertRaisesRegex(ValueError, "positive number"):
            self.add_transaction(amount="-5")
        with self.assertRaisesRegex(ValueError, "positive number"):
            self.add_transaction(amount="3.456")
        with self.assertRaisesRegex(ValueError, "expense or income"):
            self.add_transaction(kind="transfer")
        with self.assertRaisesRegex(ValueError, "maximum supported"):
            self.add_transaction(amount="99999999999999999")
        with self.assertRaisesRegex(ValueError, "maximum supported"):
            self.add_transaction(amount="1e1000000000")
        with self.assertRaisesRegex(ValueError, "YYYY-MM-DD"):
            self.add_transaction(date="20260101")

    def test_future_transactions_must_be_pending(self):
        future_date = (date.today() + timedelta(days=1)).isoformat()
        with self.assertRaisesRegex(ValueError, "future date"):
            self.add_transaction(date=future_date)

        pending = self.add_transaction(date=future_date, status="pending")
        self.assertEqual(pending["status"], "pending")

    def test_posting_a_pending_transaction_updates_balance_and_audit_history(self):
        pending = self.add_transaction(status="pending")
        self.assertEqual(finance.get_overview(self.database_path)["balance"], 0)

        status, response, _ = self.request(
            "POST", f"/api/transactions/{pending['id']}/post", {}
        )
        self.assertEqual(status, 200)
        self.assertEqual(response["transaction"]["status"], "posted")
        self.assertEqual(finance.get_overview(self.database_path)["balance"], -125.5)

        status, audit, _ = self.request(
            "GET", f"/api/transactions/{pending['id']}/events"
        )
        self.assertEqual(status, 200)
        self.assertEqual([event["event_type"] for event in audit["events"]], ["created", "posted"])
        self.assertEqual(audit["events"][-1]["previous_status"], "pending")

        status, conflict, _ = self.request(
            "POST", f"/api/transactions/{pending['id']}/post", {}
        )
        self.assertEqual(status, 409)
        self.assertIn("Only pending", conflict["error"])

        status, missing, _ = self.request(
            "POST", f"/api/transactions/{'a' * 32}/post", {}
        )
        self.assertEqual(status, 404)
        self.assertEqual(missing["error"], "Transaction not found.")

    def test_sql_filters_are_bound_and_invalid_filters_are_reported(self):
        self.add_transaction()
        status, response, _ = self.request(
            "GET", "/api/transactions?category=office%27%20OR%201%3D1--"
        )
        self.assertEqual(status, 200)
        self.assertEqual(response["transactions"], [])

        status, response, _ = self.request("GET", "/api/transactions?limit=1000")
        self.assertEqual(status, 400)
        self.assertIn("limit", response["error"])

    def test_budget_upsert_and_review_identify_watch_overage_and_duplicates(self):
        today = date.today().isoformat()
        self.add_transaction(amount="450", date=today)
        self.add_transaction(amount="450", date=today)
        self.add_transaction(merchant="Consultant", category="services", amount="1200")
        finance.upsert_budget("office", "1000", self.database_path)
        finance.upsert_budget("services", "1000", self.database_path)

        workflow = finance.run_finance_review(self.database_path)

        self.assertEqual(workflow["status"], "completed")
        self.assertEqual(len(workflow["events"]), 4)
        self.assertEqual(workflow["result"]["risks"]["possibleDuplicates"][0]["amount"], 450)
        self.assertEqual(len(workflow["result"]["risks"]["largeExpenses"]), 1)
        self.assertTrue(any(item["status"] == "watch" for item in workflow["result"]["budgets"]))
        self.assertTrue(any(item["status"] == "over_budget" for item in workflow["result"]["budgets"]))
        self.assertEqual(finance.get_workflow(workflow["id"], self.database_path)["id"], workflow["id"])

    def test_rest_routes_add_transactions_and_set_budgets(self):
        status, created, _ = self.request(
            "POST",
            "/api/transactions",
            {"merchant": "Customer", "category": "sales", "kind": "income", "amount": 2000},
        )
        self.assertEqual(status, 201)
        self.assertEqual(created["transaction"]["kind"], "income")

        status, saved, _ = self.request(
            "POST", "/api/budgets", {"category": "travel", "limit": 800}
        )
        self.assertEqual(status, 200)
        self.assertEqual(saved["budget"]["limit"], 800)
        status, data, _ = self.request("GET", "/api/budgets")
        self.assertEqual(status, 200)
        self.assertEqual(data["budgets"][0]["category"], "travel")

    def test_csv_import_is_atomic_and_export_preserves_quoted_fields(self):
        csv_text = (
            "merchant,category,amount,kind,status,date,description\r\n"
            '"North, Inc.",sales,2500,income,posted,,Customer payment\r\n'
            "Coffee shop,meals,18.75,expense,posted,,Team meeting\r\n"
            "=1+1,other,1,expense,posted,,Spreadsheet formula as text\r\n"
        )
        status, imported, _ = self.request(
            "POST", "/api/transactions/import", {"csv": csv_text}
        )
        self.assertEqual(status, 201)
        self.assertEqual(imported["imported"], 3)

        before = len(finance.list_transactions(database_path=self.database_path))
        status, duplicate, _ = self.request(
            "POST", "/api/transactions/import", {"csv": csv_text}
        )
        self.assertEqual(status, 200)
        self.assertTrue(duplicate["duplicateImport"])
        self.assertEqual(duplicate["previouslyImported"], 3)
        self.assertEqual(len(finance.list_transactions(database_path=self.database_path)), before)

        invalid_csv = (
            "merchant,category,amount\r\n"
            "Valid row,office,12\r\n"
            "Invalid row,office,-5\r\n"
        )
        status, response, _ = self.request(
            "POST", "/api/transactions/import", {"csv": invalid_csv}
        )
        self.assertEqual(status, 400)
        self.assertIn("row 3", response["error"].lower())
        self.assertEqual(len(finance.list_transactions(database_path=self.database_path)), before)

        status, bad_headers, _ = self.request(
            "POST",
            "/api/transactions/import",
            {"csv": "merchant,merchant,amount\nOffice,Office,10\n"},
        )
        self.assertEqual(status, 400)
        self.assertIn("unique", bad_headers["error"])

        status, exported, headers = self.request("GET", "/api/transactions/export")
        self.assertEqual(status, 200)
        self.assertIn("text/csv", headers["content-type"])
        self.assertIn("finance-transactions.csv", headers["content-disposition"])
        self.assertIn(b'"North, Inc."', exported)
        self.assertIn(b"'=1+1", exported)

        status, round_trip, _ = self.request(
            "POST",
            "/api/transactions/import",
            {"csv": exported.decode("utf-8-sig")},
        )
        self.assertEqual(status, 200)
        self.assertTrue(round_trip["duplicateImport"])

    def test_import_idempotency_is_stable_when_optional_dates_default_to_today(self):
        record = {"merchant": "Office", "category": "office", "amount": "25"}
        first = finance.import_transactions([record], self.database_path)

        class Tomorrow(date):
            @classmethod
            def today(cls):
                return date.today() + timedelta(days=1)

        with patch("finance.date", Tomorrow):
            second = finance.import_transactions([record], self.database_path)

        self.assertEqual(first["imported"], 1)
        self.assertTrue(second["duplicateImport"])
        self.assertEqual(len(finance.list_transactions(database_path=self.database_path)), 1)

    def test_existing_import_history_is_migrated_without_losing_fingerprints(self):
        old_database = Path(self.temporary_directory.name) / "older.sqlite3"
        with closing(sqlite3.connect(old_database)) as db:
            db.execute(
                """
                CREATE TABLE import_batches (
                    fingerprint TEXT PRIMARY KEY,
                    imported_count INTEGER NOT NULL,
                    imported_at TEXT NOT NULL
                )
                """
            )
            db.execute(
                "INSERT INTO import_batches VALUES ('previous-batch', 2, '2026-01-01T00:00:00+00:00')"
            )
            db.commit()

        finance.initialize_database(old_database)

        with closing(finance.connect(old_database)) as db:
            batch = db.execute(
                "SELECT fingerprint, resolved_fingerprint FROM import_batches"
            ).fetchone()
        self.assertEqual(batch["resolved_fingerprint"], "previous-batch")

    def test_mcp_lists_tools_executes_review_and_reports_bad_arguments(self):
        initialized = mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 0,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18"},
            },
            self.database_path,
        )
        self.assertEqual(initialized["result"]["protocolVersion"], "2025-06-18")

        discovery = mcp_request(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, self.database_path
        )
        self.assertEqual(len(discovery["result"]["tools"]), 4)

        review = mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "run_finance_review", "arguments": {}},
            },
            self.database_path,
        )
        self.assertEqual(review["result"]["structuredContent"]["status"], "completed")

        invalid = mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "list_transactions", "arguments": {"limit": 500}},
            },
            self.database_path,
        )
        self.assertEqual(invalid["error"]["code"], -32602)
        self.assertIsNone(
            mcp_request({"jsonrpc": "2.0", "method": "notifications/initialized"})
        )

        recorded = mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "record_transaction",
                    "arguments": {
                        "merchant": "Customer",
                        "category": "sales",
                        "amount": 500,
                        "kind": "income",
                    },
                },
            },
            self.database_path,
        )
        self.assertEqual(
            recorded["result"]["structuredContent"]["merchant"], "Customer"
        )

    def test_mcp_http_route_negotiates_and_requires_protocol_version(self):
        status, initialized, headers = self.request(
            "POST",
            "/mcp",
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18"},
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers["MCP-Protocol-Version"], "2025-06-18")
        self.assertEqual(initialized["result"]["protocolVersion"], "2025-06-18")

        status, error, _ = self.request("POST", "/mcp", {
            "jsonrpc": "2.0", "id": 2, "method": "tools/list",
        })
        self.assertEqual(status, 400)
        self.assertIn("MCP-Protocol-Version", error["error"])

        status, tools, headers = handle_request(
            "POST",
            "/mcp",
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            self.database_path,
            request_headers={"MCP-Protocol-Version": "2025-06-18"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(tools["result"]["tools"]), 4)
        self.assertEqual(headers["MCP-Protocol-Version"], "2025-06-18")

    def test_a2a_message_returns_a_retrievable_review_task(self):
        submitted = a2a_request(
            {
                "jsonrpc": "2.0",
                "id": "request-1",
                "method": "message/send",
                "params": {
                    "message": {"parts": [{"type": "text", "text": "Review this month's spend"}]}
                },
            },
            self.database_path,
        )
        task_id = submitted["result"]["id"]
        self.assertEqual(submitted["result"]["status"]["state"], "completed")

        retrieved = a2a_request(
            {
                "jsonrpc": "2.0",
                "id": "request-2",
                "method": "tasks/get",
                "params": {"id": task_id},
            },
            self.database_path,
        )
        self.assertEqual(retrieved["result"]["id"], task_id)
        self.assertIn(
            "data", retrieved["result"]["artifacts"][0]["parts"][0]
        )

    def test_protocol_discovery_advertises_configured_origin(self):
        status, protocols, _ = self.request("GET", "/api/protocols")
        self.assertEqual(status, 200)
        self.assertEqual(protocols["mcp"]["endpoint"], "http://localhost:8000/mcp")
        self.assertIn("record_transaction", protocols["mcp"]["tools"])
        status, card, _ = self.request("GET", "/.well-known/agent-card.json")
        self.assertEqual(status, 200)
        self.assertEqual(card["url"], "http://localhost:8000/a2a")

    def test_serves_home_page_and_returns_clear_unknown_route_errors(self):
        status, page, headers = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"Finance Operations", page)
        self.assertIn("text/html", headers["content-type"])

        status, response, _ = self.request("GET", "/api/unknown")
        self.assertEqual(status, 404)
        self.assertEqual(response["error"], "API route not found.")


if __name__ == "__main__":
    unittest.main()
