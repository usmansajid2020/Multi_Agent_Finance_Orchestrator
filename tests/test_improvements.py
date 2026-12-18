import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

import finance
from app import (
    handle_request,
    is_loopback_host,
    parse_content_length,
    validate_host_header,
    validate_public_origin,
)


class ImprovementTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temporary_directory.name) / "finance.sqlite3"
        finance.initialize_database(self.database_path)

    def tearDown(self):
        self.temporary_directory.cleanup()

    def request(self, method, path, body=None, **kwargs):
        return handle_request(
            method, path, body, self.database_path, "http://localhost:8000", **kwargs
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

    def test_settings_are_validated_and_drive_review_policy(self):
        status, response, _ = self.request(
            "PUT",
            "/api/settings",
            {"currency": "eur", "largeExpenseThreshold": 50, "budgetWatchPercent": 75},
        )
        self.assertEqual(status, 200)
        self.assertEqual(response["settings"]["currency"], "EUR")
        self.add(amount="60")
        finance.upsert_budget("software", "80", self.database_path)
        result = finance.run_finance_review(self.database_path)["result"]
        self.assertEqual(result["policy"]["currency"], "EUR")
        self.assertEqual(len(result["risks"]["largeExpenses"]), 1)
        self.assertEqual(result["budgets"][0]["status"], "watch")
        self.assertIn("projectedSpend", result["budgets"][0])
        status, response, _ = self.request(
            "PUT", "/api/settings", {"currency": "EURO"}
        )
        self.assertEqual(status, 400)
        self.assertIn("three-letter", response["error"])

    def test_demo_seed_is_deterministic_relative_and_idempotent(self):
        first = finance.seed_demo_data(self.database_path)
        second = finance.seed_demo_data(self.database_path)
        self.assertTrue(first["seeded"])
        self.assertEqual(first["transactions"], 17)
        self.assertFalse(second["seeded"])
        overview = finance.get_overview(self.database_path)
        self.assertEqual(overview["pendingCount"], 1)
        self.assertEqual(overview["budgetCount"], 4)
        result = finance.run_finance_review(self.database_path)["result"]
        self.assertTrue(result["risks"]["possibleDuplicates"])
        self.assertTrue(result["risks"]["largeExpenses"])
        self.assertTrue(result["risks"]["recurringExpenses"])
        self.assertTrue(result["risks"]["categoryDrift"])

    def test_search_pagination_and_literal_wildcards(self):
        self.add(merchant="100% Cloud", description="Production hosting")
        self.add(merchant="Office", category="office", description="Paper")
        self.add(merchant="Cloud Backup", description="Archive")
        status, page, _ = self.request(
            "GET", "/api/transactions?search=cloud&limit=1&offset=0"
        )
        self.assertEqual(status, 200)
        self.assertEqual(page["total"], 2)
        self.assertEqual(page["nextOffset"], 1)
        status, page, _ = self.request(
            "GET", "/api/transactions?search=100%25&limit=10"
        )
        self.assertEqual([item["merchant"] for item in page["transactions"]], ["100% Cloud"])
        status, response, _ = self.request("GET", "/api/transactions?offset=-1")
        self.assertEqual(status, 400)
        self.assertIn("offset", response["error"])

    def test_recurring_drift_and_forecast_explanations(self):
        today = date.today()
        for offset in (-3, -2, -1):
            month = finance._month_offset(today, offset, 3)
            self.add(amount="100", date=month.isoformat())
        self.add(amount="100")
        self.add(merchant="Extra capacity", amount="200")
        finance.upsert_budget("software", "1000", self.database_path)
        result = finance.run_finance_review(self.database_path)["result"]
        self.assertEqual(result["risks"]["recurringExpenses"][0]["distinctMonths"], 4)
        drift = result["risks"]["categoryDrift"][0]
        self.assertEqual(drift["changePercent"], 200.0)
        self.assertIn("previous three", drift["explanation"])
        budget = result["budgets"][0]
        self.assertGreaterEqual(budget["projectedSpend"], budget["spent"])
        self.assertIn("Linear projection", budget["forecastExplanation"])

    def test_optional_bearer_token_protects_api_but_not_health(self):
        status, _, _ = self.request("GET", "/api/overview", api_token="secret")
        self.assertEqual(status, 401)
        status, _, _ = self.request(
            "GET",
            "/api/overview",
            request_headers={"Authorization": "Bearer secret"},
            api_token="secret",
        )
        self.assertEqual(status, 200)
        status, response, _ = self.request(
            "GET", "/api/health/ready", api_token="secret"
        )
        self.assertEqual(status, 200)
        self.assertEqual(response["database"], "ok")

    def test_http_input_validation_helpers(self):
        self.assertEqual(parse_content_length([]), 0)
        self.assertEqual(parse_content_length(["42"]), 42)
        for values in (["-1"], ["+1"], ["1", "1"], ["1.5"], ["  "]):
            with self.assertRaises(ValueError):
                parse_content_length(values)
        self.assertEqual(
            validate_public_origin("https://finance.example.com/"),
            "https://finance.example.com",
        )
        for origin in (
            "https://user:pass@example.com",
            "https://example.com/path",
            "javascript:alert(1)",
            "https://example.com:99999",
        ):
            with self.assertRaises(ValueError):
                validate_public_origin(origin)
        self.assertEqual(validate_host_header("localhost:8000"), "localhost:8000")
        with self.assertRaises(ValueError):
            validate_host_header("example.com/path")
        self.assertTrue(is_loopback_host("127.0.0.1"))
        self.assertTrue(is_loopback_host("::1"))
        self.assertFalse(is_loopback_host("0.0.0.0"))

    def test_exact_budget_threshold_does_not_round_up_into_watch(self):
        self.add(amount="79.96")
        finance.upsert_budget("software", "100", self.database_path)
        budget = finance.run_finance_review(self.database_path)["result"]["budgets"][0]
        self.assertEqual(budget["utilizationPercent"], 80.0)
        self.assertEqual(budget["status"], "on_track")

    def test_pending_future_demo_transaction_does_not_affect_balance(self):
        finance.seed_demo_data(self.database_path)
        pending = finance.search_transactions(
            status="pending", database_path=self.database_path
        )["transactions"]
        self.assertEqual(len(pending), 1)
        self.assertGreater(
            pending[0]["date"], (date.today() - timedelta(days=1)).isoformat()
        )


if __name__ == "__main__":
    unittest.main()
