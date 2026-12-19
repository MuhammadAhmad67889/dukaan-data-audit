import os
import tempfile
import unittest

from audit import (
    audit_rows,
    count_reasons,
    customer_totals,
    format_reconciliation,
    format_sales_summary,
    format_product_totals,
    format_summary,
    product_totals,
    read_rows,
    reconciliation,
    sales_summary,
    summarize,
    write_quarantine,
)

FIXTURE = os.path.join(os.path.dirname(__file__), "fixture.csv")


class AuditFixtureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = audit_rows(read_rows(FIXTURE))

    def test_every_row_is_accounted_for(self):
        total = len(self.result["clean"]) + len(self.result["quarantined"])
        self.assertEqual(total, 10)

    def test_reason_counts_match_the_fixture(self):
        counts = count_reasons(self.result["quarantined"])
        self.assertEqual(counts["cancellation"], 1)
        # The other negative row is the cancellation itself.
        self.assertEqual(counts["negative_quantity"], 1)
        self.assertEqual(counts["missing_customer"], 2)
        self.assertEqual(counts["zero_or_negative_price"], 1)
        self.assertEqual(counts["exact_duplicate"], 1)

    def test_summary_counts_add_up(self):
        summary = summarize(self.result)
        self.assertEqual(summary["total_rows"], 10)
        self.assertEqual(summary["clean_rows"], 4)
        self.assertEqual(summary["quarantined_rows"], 6)
        self.assertEqual(summary["reasons"]["missing_customer"], 2)

    def test_clean_rows_have_no_reasons(self):
        self.assertEqual(len(self.result["clean"]), 4)

    def test_messy_rows_are_flagged_not_crashed_on(self):
        rows = [
            {"InvoiceNo": "123", "Quantity": "", "CustomerID": "1", "UnitPrice": "2.5"},
            {"InvoiceNo": None, "Quantity": "2", "CustomerID": None, "UnitPrice": "£3"},
            {"InvoiceNo": "124", "Quantity": "2.0", "CustomerID": "1", "UnitPrice": "2.5"},
        ]
        result = audit_rows(rows)
        # The "2.0" quantity reads fine, so that row stays clean.
        self.assertEqual(len(result["clean"]), 1)
        counts = count_reasons(result["quarantined"])
        self.assertEqual(counts["unreadable_quantity"], 1)
        self.assertEqual(counts["unreadable_price"], 1)
        self.assertEqual(counts["missing_customer"], 1)


    def test_quarantine_export_keeps_rows_and_reasons(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "quarantine.csv")
            write_quarantine(path, self.result["quarantined"])
            exported = read_rows(path)

        self.assertEqual(len(exported), 6)
        reasons = [row["reasons"] for row in exported]
        self.assertIn("cancellation", reasons)
        self.assertEqual(reasons.count("missing_customer"), 2)
        # Original columns survive the round trip.
        self.assertEqual(exported[0]["InvoiceNo"], "536365")

    def test_summary_text_is_plain(self):
        text = format_summary(summarize(self.result))
        self.assertIn("Total rows: 10", text)
        self.assertIn("Held back: 6", text)
        self.assertIn("missing_customer: 2", text)

    def test_sales_numbers_use_clean_rows_only(self):
        # The duplicate, cancellation, and missing-customer rows are held
        # back, so none of their money reaches these totals.
        sales = sales_summary(self.result["clean"])
        self.assertEqual(sales["revenue"], 62.04)
        self.assertEqual(sales["orders"], 3)
        self.assertEqual(sales["customers"], 2)
        self.assertEqual(sales["repeat_customers"], 1)
        self.assertEqual(sales["average_order_value"], 20.68)

    def test_reconciliation_explains_the_gap(self):
        # Raw counts the duplicate, the cancellation, both
        # missing-customer rows and the negative row. Clean does not.
        reconciled = reconciliation(self.result)
        self.assertEqual(reconciled["raw_revenue"], 174.86)
        self.assertEqual(reconciled["held_back_revenue"], 112.82)
        self.assertEqual(reconciled["clean_revenue"], 62.04)
        self.assertEqual(reconciled["unreadable_rows"], 0)
        # The three numbers must tie back together.
        self.assertAlmostEqual(
            reconciled["raw_revenue"] - reconciled["held_back_revenue"],
            reconciled["clean_revenue"],
        )
        self.assertIn("Raw revenue: 174.86", format_reconciliation(reconciled))

    def test_customer_totals_use_clean_rows_only(self):
        customers = customer_totals(self.result["clean"])
        self.assertEqual(
            customers,
            [
                {"customer_id": "17850", "revenue": 46.74, "orders": 2},
                {"customer_id": "13047", "revenue": 15.30, "orders": 1},
            ],
        )

    def test_product_totals_use_clean_rows_only(self):
        # The duplicate lantern row is held back, so its 20.34 is
        # counted once, not twice.
        products = product_totals(self.result["clean"])
        self.assertEqual(products[0]["stock_code"], "71053")
        self.assertEqual(products[0]["revenue"], 20.34)
        self.assertEqual(products[0]["units"], 6)
        self.assertEqual(sum(p["revenue"] for p in products), 62.04)
        self.assertIn("WHITE METAL LANTERN (71053): 20.34", format_product_totals(products))

    def test_sales_text_is_plain(self):
        text = format_sales_summary(sales_summary(self.result["clean"]))
        self.assertIn("Revenue: 62.04", text)
        self.assertIn("Repeat customers: 1", text)


if __name__ == "__main__":
    unittest.main()
