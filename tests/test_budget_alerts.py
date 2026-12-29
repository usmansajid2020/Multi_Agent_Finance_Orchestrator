import tempfile
import unittest
from datetime import date
from pathlib import Path

import finance
from app import handle_request


class BudgetAlertTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temporary_directory.name) / "finance.sqlite3"
        finance.initialize_database(self.database_path)
        self.month = date.today().strftime("%Y-%m")
        self.day = date.today().replace(day=1).isoformat()

    def tearDown(self):
        self.temporary_directory.cleanup()

    def spend(self, category, amount, status="posted", merchant="Shop"):
        return finance.create_transaction(
            {
                "merchant": merchant,
                "category": category,
                "kind": "expense",
                "amount": amount,
                "status": status,
                "date": self.day,
                "description": merchant,
            },
            self.database_path,
        )

    def request(self, method, path, payload=None):
        status, body, _ = handle_request(
            method, path, payload, self.database_path, "http://localhost:8000"
        )
        return status, body or {}

    def test_default_thresholds_warn_then_critical(self):
        finance.upsert_budget("software", "100.00", self.database_path)
        self.spend("software", "85.00")
        result = finance.evaluate_budget_alerts(self.month, self.database_path)
        self.assertEqual(result["summary"]["warning"], 1)
        self.assertEqual(result["summary"]["critical"], 0)
        alert = result["alerts"][0]
        self.assertEqual(alert["level"], "warning")
        self.assertEqual(alert["thresholdPercent"], 80)
        self.assertEqual(alert["utilizationPercent"], 85.0)
        self.assertEqual(alert["remaining"], 15.0)

        self.spend("software", "30.00", merchant="Other")
        result = finance.evaluate_budget_alerts(self.month, self.database_path)
        self.assertEqual(result["summary"]["critical"], 1)
        critical = result["alerts"][0]  # critical sorts first
        self.assertEqual(critical["level"], "critical")
        self.assertEqual(critical["spent"], 115.0)
        self.assertEqual(critical["overBy"], 15.0)
        self.assertIn("115% of its", critical["message"])

    def test_custom_thresholds_and_pending_never_triggers(self):
        budget = finance.upsert_budget(
            "travel", "200.00", self.database_path,
            warn_percent=50, alert_percent=90,
        )
        self.assertEqual(budget["warnPercent"], 50)
        self.assertEqual(budget["alertPercent"], 90)
        self.assertTrue(budget["customThresholds"])
        self.spend("travel", "150.00", status="pending")
        result = finance.evaluate_budget_alerts(self.month, self.database_path)
        self.assertEqual(result["alerts"], [])
        self.spend("travel", "100.00")
        result = finance.evaluate_budget_alerts(self.month, self.database_path)
        self.assertEqual([a["level"] for a in result["alerts"]], ["warning"])
        self.assertEqual(result["alerts"][0]["pending"], 150.0)

    def test_thresholds_preserved_cleared_and_validated(self):
        finance.upsert_budget(
            "office", "100.00", self.database_path,
            warn_percent=60, alert_percent=95,
        )
        kept = finance.upsert_budget("office", "120.00", self.database_path)
        self.assertEqual((kept["warnPercent"], kept["alertPercent"]), (60, 95))
        cleared = finance.upsert_budget(
            "office", "120.00", self.database_path,
            warn_percent=None, alert_percent=None,
        )
        self.assertEqual(
            (cleared["warnPercent"], cleared["alertPercent"]), (80, 100.0)
        )
        self.assertFalse(cleared["customThresholds"])
        with self.assertRaisesRegex(ValueError, "below alert percent"):
            finance.upsert_budget(
                "office", "120.00", self.database_path, warn_percent=100
            )
        with self.assertRaisesRegex(ValueError, "Warn percent must be a number"):
            finance.upsert_budget(
                "office", "120.00", self.database_path, warn_percent="soon"
            )

    def test_acknowledge_dedupe_resolve_and_reopen(self):
        finance.upsert_budget("software", "100.00", self.database_path)
        transaction = self.spend("software", "90.00")
        first = finance.evaluate_budget_alerts(self.month, self.database_path)
        again = finance.evaluate_budget_alerts(self.month, self.database_path)
        self.assertEqual(len(again["alerts"]), 1)  # no duplicate rows
        alert_id = first["alerts"][0]["id"]
        acknowledged = finance.acknowledge_budget_alert(
            alert_id, self.database_path
        )
        self.assertEqual(acknowledged["status"], "acknowledged")
        self.assertIsNotNone(acknowledged["acknowledgedAt"])
        # Acknowledgement survives re-evaluation and is idempotent.
        finance.evaluate_budget_alerts(self.month, self.database_path)
        self.assertEqual(
            finance.acknowledge_budget_alert(alert_id, self.database_path)["status"],
            "acknowledged",
        )
        # Dropping below the threshold resolves the alert.
        finance.delete_transaction(transaction["id"], self.database_path)
        resolved = finance.evaluate_budget_alerts(self.month, self.database_path)
        self.assertEqual(resolved["summary"]["resolved"], 1)
        with self.assertRaises(finance.BudgetAlertStateConflictError):
            finance.acknowledge_budget_alert(alert_id, self.database_path)
        # Crossing again reopens the same alert as active.
        self.spend("software", "95.00", merchant="Back")
        reopened = finance.evaluate_budget_alerts(self.month, self.database_path)
        self.assertEqual(reopened["alerts"][0]["id"], alert_id)
        self.assertEqual(reopened["alerts"][0]["status"], "active")
        self.assertIsNone(reopened["alerts"][0]["resolvedAt"])
        with self.assertRaises(finance.BudgetAlertNotFoundError):
            finance.acknowledge_budget_alert("missing", self.database_path)

    def test_other_months_and_filters(self):
        finance.upsert_budget("software", "100.00", self.database_path)
        self.spend("software", "90.00")
        finance.evaluate_budget_alerts(self.month, self.database_path)
        empty = finance.list_budget_alerts("2000-01", database_path=self.database_path)
        self.assertEqual(empty["alerts"], [])
        warnings = finance.list_budget_alerts(
            self.month, level="warning", database_path=self.database_path
        )
        self.assertEqual(len(warnings["alerts"]), 1)
        with self.assertRaisesRegex(ValueError, "YYYY-MM"):
            finance.evaluate_budget_alerts("2026-13", self.database_path)
        with self.assertRaisesRegex(ValueError, "Status must be"):
            finance.list_budget_alerts(
                self.month, status="open", database_path=self.database_path
            )

    def test_api_routes(self):
        status, body = self.request(
            "POST", "/api/budgets",
            {"category": "software", "limit": 100, "warnPercent": 50},
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["budget"]["warnPercent"], 50)
        status, body = self.request(
            "POST", "/api/budgets",
            {"category": "software", "limit": 100, "surprise": 1},
        )
        self.assertEqual(status, 400)
        self.spend("software", "60.00")
        status, body = self.request("GET", "/api/budgets/alerts")
        self.assertEqual(status, 200)
        self.assertEqual(body["summary"]["warning"], 1)
        alert_id = body["alerts"][0]["id"]
        status, body = self.request(
            "POST", f"/api/budgets/alerts/{alert_id}/acknowledge", {}
        )
        self.assertEqual(body["alert"]["status"], "acknowledged")
        status, _ = self.request(
            "POST",
            "/api/budgets/alerts/00000000-0000-0000-0000-000000000000/acknowledge",
            {},
        )
        self.assertEqual(status, 404)
        status, body = self.request(
            "POST", "/api/budgets/alerts/evaluate", {"month": self.month}
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["summary"]["acknowledged"], 1)
        status, _ = self.request("GET", "/api/budgets/alerts?evaluate=maybe")
        self.assertEqual(status, 400)
        status, body = self.request("GET", "/api/budgets")
        self.assertEqual(body["budgets"][0]["alertPercent"], 100.0)

    def test_review_includes_budget_alerts(self):
        finance.upsert_budget("software", "100.00", self.database_path)
        self.spend("software", "110.00")
        result = finance.run_finance_review(self.database_path)["result"]
        self.assertEqual(result["budgetAlerts"]["summary"]["critical"], 1)
        self.assertEqual(result["budgets"][0]["status"], "over_budget")
        self.assertEqual(result["budgets"][0]["alertPercent"], 100.0)


if __name__ == "__main__":
    unittest.main()
