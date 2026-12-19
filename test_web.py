import unittest

from web import parse_csv_text, render_page, render_report

HEADER = "InvoiceNo,StockCode,Description,Quantity,InvoiceDate,UnitPrice,CustomerID,Country"


class WebReportTests(unittest.TestCase):
    def test_report_shows_clean_and_held_back(self):
        rows = parse_csv_text(
            HEADER + "\n"
            "1001,A1,Lantern,2,2026-12-01,5.00,17850,UK\n"
            "C1002,A1,Lantern,-2,2026-12-01,5.00,17850,UK\n"
        )
        page = render_report(rows)
        self.assertIn("Clean rows", page)
        self.assertIn("Held back", page)
        self.assertIn("cancellation", page)
        self.assertIn("10.00", page)

    def test_report_escapes_product_names(self):
        rows = parse_csv_text(
            HEADER + "\n1001,A1,<script>alert(1)</script>,1,2026-12-01,5.00,17850,UK\n"
        )
        page = render_report(rows)
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn("&lt;script&gt;", page)

    def test_page_has_the_form(self):
        page = render_page()
        self.assertIn("Run the audit", page)
        self.assertIn('name="csv_text"', page)


if __name__ == "__main__":
    unittest.main()


class WebSafetyTests(unittest.TestCase):
    def test_report_shows_reconciliation_and_downloads(self):
        rows = parse_csv_text(
            HEADER + "\n1001,A1,Lantern,2,2026-12-01,5.00,17850,UK\n")
        page = render_report(rows)
        self.assertIn("Can I trust these numbers?", page)
        self.assertIn("Balanced", page)
        self.assertIn("/download/quarantine", page)
        self.assertIn("Dataset fingerprint", page)

    def test_reason_filter(self):
        rows = parse_csv_text(
            HEADER + "\n"
            "C1,A1,Lantern,-2,2026-12-01,5.00,17850,UK\n"
            "1002,A1,Lantern,2,2026-12-01,5.00,,UK\n")
        page = render_report(rows, reason_filter="missing_customer")
        self.assertIn("Customer ID is missing", page)
        self.assertNotIn("Cancelled invoice</td>", page)
