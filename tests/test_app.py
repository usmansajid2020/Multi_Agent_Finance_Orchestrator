import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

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

    def test_transaction_validation_rejects_bad_amount_and_type(self):
        with self.assertRaisesRegex(ValueError, "positive number"):
            self.add_transaction(amount="-5")
        with self.assertRaisesRegex(ValueError, "positive number"):
            self.add_transaction(amount="3.456")
        with self.assertRaisesRegex(ValueError, "expense or income"):
            self.add_transaction(kind="transfer")

    def test_future_transactions_must_be_pending(self):
        future_date = (date.today() + timedelta(days=1)).isoformat()
        with self.assertRaisesRegex(ValueError, "future date"):
            self.add_transaction(date=future_date)

        pending = self.add_transaction(date=future_date, status="pending")
        self.assertEqual(pending["status"], "pending")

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
        self.assertEqual(len(discovery["result"]["tools"]), 3)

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
        self.assertEqual(len(tools["result"]["tools"]), 3)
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
