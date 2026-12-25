import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

import finance
from app import handle_request


class CategorySummaryTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temporary_directory.name) / "finance.sqlite3"
        finance.initialize_database(self.database_path)
        self.today = date.today()
        records = [
            ("Cloudhost", "software", "expense", "30.00", "posted", 2),
            ("Toolco", "software", "expense", "10.00", "posted", 1),
            ("Airline", "travel", "expense", "60.00", "posted", 1),
            ("Employer", "salary", "income", "500.00", "posted", 1),
            ("Pendinghost", "software", "expense", "99.00", "pending", 0),
            ("Oldhost", "software", "expense", "1000.00", "posted", 40),
        ]
        for merchant, category, kind, amount, status, days_ago in records:
            finance.create_transaction(
                {
                    "merchant": merchant,
                    "category": category,
                    "kind": kind,
                    "amount": amount,
                    "status": status,
                    "date": (self.today - timedelta(days=days_ago)).isoformat(),
                    "description": merchant,
                },
                self.database_path,
            )

    def tearDown(self):
        self.temporary_directory.cleanup()

    def request(self, path):
        return handle_request(
            "GET", path, None, self.database_path, "http://localhost:8000"
        )

    def day(self, days_ago):
        return (self.today - timedelta(days=days_ago)).isoformat()

    def test_posted_totals_shares_and_sorting(self):
        result = finance.category_summary(
            date_from=self.day(7), date_to=self.day(0),
            database_path=self.database_path,
        )
        self.assertEqual(result["transactionCount"], 4)
        self.assertEqual(result["totals"], {"expense": 100.0, "income": 500.0})
        expenses = [row for row in result["categories"] if row["kind"] == "expense"]
        self.assertEqual(
            [(row["category"], row["total"], row["count"]) for row in expenses],
            [("travel", 60.0, 1), ("software", 40.0, 2)],
        )
        software = expenses[1]
        self.assertEqual(software["average"], 20.0)
        self.assertEqual(software["sharePercent"], 40.0)

    def test_endpoint_filters_and_status_modes(self):
        status, response, _ = self.request(
            f"/api/reports/categories?from={self.day(7)}&kind=expense"
        )
        self.assertEqual(status, 200)
        self.assertEqual(response["totals"], {"expense": 100.0})
        self.assertTrue(all(row["kind"] == "expense" for row in response["categories"]))

        status, response, _ = self.request("/api/reports/categories?status=pending")
        self.assertEqual(status, 200)
        self.assertEqual(response["transactionCount"], 1)
        self.assertEqual(response["categories"][0]["total"], 99.0)

        status, response, _ = self.request(
            f"/api/reports/categories?from={self.day(7)}&status=all"
        )
        self.assertEqual(status, 200)
        self.assertEqual(response["transactionCount"], 5)

    def test_invalid_filters_are_rejected(self):
        for path in (
            "/api/reports/categories?kind=transfer",
            "/api/reports/categories?status=cleared",
            f"/api/reports/categories?from={self.day(0)}&to={self.day(1)}",
            "/api/reports/categories?from=not-a-date",
        ):
            status, response, _ = self.request(path)
            self.assertEqual(status, 400, path)
            self.assertIn("error", response)

    def test_empty_range_returns_zero_totals(self):
        result = finance.category_summary(
            date_from=self.day(20), date_to=self.day(10),
            database_path=self.database_path,
        )
        self.assertEqual(result["categories"], [])
        self.assertEqual(result["totals"], {"expense": 0, "income": 0})
        self.assertEqual(result["transactionCount"], 0)


if __name__ == "__main__":
    unittest.main()
