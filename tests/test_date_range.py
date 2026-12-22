import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

import finance
from app import handle_request


class DateRangeTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temporary_directory.name) / "finance.sqlite3"
        finance.initialize_database(self.database_path)
        self.today = date.today()
        for merchant, days_ago in (
            ("Oldhost", 30),
            ("Midhost", 10),
            ("Recenthost", 1),
            ("Todayhost", 0),
        ):
            finance.create_transaction(
                {
                    "merchant": merchant,
                    "category": "software",
                    "kind": "expense",
                    "amount": "10.00",
                    "status": "posted",
                    "date": (self.today - timedelta(days=days_ago)).isoformat(),
                    "description": "Hosting",
                },
                self.database_path,
            )

    def tearDown(self):
        self.temporary_directory.cleanup()

    def request(self, method, path, body=None):
        return handle_request(
            method, path, body, self.database_path, "http://localhost:8000"
        )

    def day(self, days_ago):
        return (self.today - timedelta(days=days_ago)).isoformat()

    def test_listing_bounds_are_inclusive(self):
        status, response, _ = self.request(
            "GET", f"/api/transactions?from={self.day(10)}&to={self.day(1)}"
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            [item["merchant"] for item in response["transactions"]],
            ["Recenthost", "Midhost"],
        )
        self.assertEqual(response["total"], 2)

    def test_single_bounds_and_combined_filters(self):
        status, response, _ = self.request(
            "GET", f"/api/transactions?from={self.day(1)}"
        )
        self.assertEqual(status, 200)
        self.assertEqual(response["total"], 2)

        status, response, _ = self.request(
            "GET",
            f"/api/transactions?to={self.day(10)}&category=software&status=posted",
        )
        self.assertEqual(status, 200)
        self.assertEqual(response["total"], 2)

        result = finance.search_transactions(
            date_from=self.day(5),
            date_to=self.day(2),
            database_path=self.database_path,
        )
        self.assertEqual(result["total"], 0)
        self.assertEqual(result["transactions"], [])

    def test_invalid_ranges_are_rejected(self):
        for path in (
            "/api/transactions?from=22-12-2026",
            "/api/transactions?to=2026-13-01",
            f"/api/transactions?from={self.day(1)}&to={self.day(10)}",
            "/api/transactions/export?from=not-a-date",
        ):
            status, response, _ = self.request("GET", path)
            self.assertEqual(status, 400, path)
            self.assertIn("error", response)

        with self.assertRaisesRegex(ValueError, "YYYY-MM-DD"):
            finance.search_transactions(
                date_from=20261222, database_path=self.database_path
            )
        with self.assertRaisesRegex(ValueError, "on or before"):
            finance.export_transactions(
                self.database_path, date_from=self.day(0), date_to=self.day(1)
            )

    def test_export_honours_the_date_range(self):
        status, body, headers = self.request(
            "GET", f"/api/transactions/export?from={self.day(10)}&to={self.day(10)}"
        )
        self.assertEqual(status, 200)
        self.assertIn("text/csv", headers["content-type"])
        text = body.decode("utf-8-sig")
        self.assertIn("Midhost", text)
        self.assertNotIn("Oldhost", text)
        self.assertNotIn("Todayhost", text)

        exported = finance.export_transactions(self.database_path)
        self.assertEqual(len(exported), 4)


if __name__ == "__main__":
    unittest.main()
