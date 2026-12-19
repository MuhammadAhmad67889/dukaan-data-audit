import csv
import os
import tempfile
import unittest
from decimal import Decimal

from audit import (
    audit_rows,
    count_reasons,
    customer_rfm,
    customer_totals,
    format_customer_rfm,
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
            {"InvoiceNo": "124", "Quantity": "2.0", "CustomerID": "1", "UnitPrice": "2.5", "InvoiceDate": "2026-12-01"},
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
            with open(path, newline="", encoding="utf-8") as handle:
                exported = list(csv.DictReader(handle))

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
        self.assertEqual(sales["revenue"], Decimal("62.04"))
        self.assertEqual(sales["orders"], 3)
        self.assertEqual(sales["customers"], 2)
        self.assertEqual(sales["repeat_customers"], 1)
        self.assertEqual(sales["average_order_value"], Decimal("20.68"))

    def test_reconciliation_explains_the_gap(self):
        # Raw counts the duplicate, the cancellation, both
        # missing-customer rows and the negative row. Clean does not.
        reconciled = reconciliation(self.result)
        self.assertEqual(reconciled["raw_revenue"], Decimal("174.86"))
        self.assertEqual(reconciled["held_back_revenue"], Decimal("112.82"))
        self.assertEqual(reconciled["clean_revenue"], Decimal("62.04"))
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
                {"customer_id": "17850", "revenue": Decimal("46.74"), "orders": 2, "first_order": "2010-12-01", "last_order": "2010-12-01"},
                {"customer_id": "13047", "revenue": Decimal("15.30"), "orders": 1, "first_order": "2010-12-01", "last_order": "2010-12-01"},
            ],
        )

    def test_product_totals_use_clean_rows_only(self):
        # The duplicate lantern row is held back, so its 20.34 is
        # counted once, not twice.
        products = product_totals(self.result["clean"])
        self.assertEqual(products[0]["stock_code"], "71053")
        self.assertEqual(products[0]["revenue"], Decimal("20.34"))
        self.assertEqual(products[0]["units"], 6)
        self.assertEqual(sum(p["revenue"] for p in products), Decimal("62.04"))
        self.assertIn("WHITE METAL LANTERN (71053): 20.34", format_product_totals(products))

    def test_rfm_uses_clean_rows_and_skips_segments_on_tiny_files(self):
        # The cancellation is dated after 17850's clean orders, but it is
        # held back, so it must not make the customer look more recent.
        customers = customer_rfm(self.result["clean"])
        self.assertEqual(
            customers,
            [
                {"customer_id": "17850", "recency_days": 0, "frequency": 2,
                 "monetary": Decimal("46.74"), "segment": None, "reference_date": "2010-12-02"},
                {"customer_id": "13047", "recency_days": 0, "frequency": 1,
                 "monetary": Decimal("15.30"), "segment": None, "reference_date": "2010-12-02"},
            ],
        )
        self.assertEqual(sum(c["monetary"] for c in customers), Decimal("62.04"))
        self.assertIn("at least 5 dated customers", format_customer_rfm(customers))

    def test_rfm_segments_when_there_are_enough_customers(self):
        rows = []
        # Customer 1 buys often and recently; customer 6 bought once,
        # long before the newest order in the file.
        plans = [
            ("1", ["2026-12-10", "2026-12-09", "2026-12-08", "2026-12-07"]),
            ("2", ["2026-12-09", "2026-12-01", "2026-11-20"]),
            ("3", ["2026-12-05", "2026-11-25"]),
            ("4", ["2026-11-15"]),
            ("5", ["2026-11-10", "2026-11-01", "2026-10-20", "2026-10-10"]),
            ("6", ["2026-10-01"]),
        ]
        invoice = 1000
        for customer_id, dates in plans:
            for date in dates:
                invoice += 1
                rows.append({
                    "InvoiceNo": str(invoice), "StockCode": "A1",
                    "Description": "Lantern", "Quantity": "1",
                    "InvoiceDate": date, "UnitPrice": "10.00",
                    "CustomerID": customer_id, "Country": "UK",
                })
        customers = {c["customer_id"]: c for c in customer_rfm(audit_rows(rows)["clean"])}
        self.assertEqual(customers["1"]["recency_days"], 0)
        self.assertEqual(customers["1"]["frequency"], 4)
        self.assertEqual(customers["1"]["segment"], "champion")
        self.assertEqual(customers["6"]["recency_days"], 70)
        self.assertEqual(customers["6"]["segment"], "gone quiet")

    def test_sales_text_is_plain(self):
        text = format_sales_summary(sales_summary(self.result["clean"]))
        self.assertIn("Revenue: 62.04", text)
        self.assertIn("Repeat customers: 1", text)


if __name__ == "__main__":
    unittest.main()


class IngestionAndSafetyTests(unittest.TestCase):
    HEADER = ("InvoiceNo,StockCode,Description,Quantity,InvoiceDate,"
              "UnitPrice,CustomerID,Country")

    def test_bom_semicolons_and_aliases(self):
        from audit import parse_csv_text
        rows = parse_csv_text(
            "\ufeffinvoice_no;sku;product;qty;date;price;customer_id;country\n"
            "1;A1;Lantern;2;2026-12-01;5.00;17850.0;UK\n")
        self.assertEqual(rows[0]["InvoiceNo"], "1")
        result = audit_rows(rows)
        self.assertEqual(len(result["clean"]), 1)
        # Spreadsheet customer ids lose the trailing .0 in totals.
        self.assertEqual(customer_totals(result["clean"])[0]["customer_id"], "17850")

    def test_missing_columns_and_empty_input_are_plain_errors(self):
        from audit import AuditInputError, parse_csv_text
        with self.assertRaises(AuditInputError):
            parse_csv_text("InvoiceNo,Quantity\n1,2\n")
        with self.assertRaises(AuditInputError):
            parse_csv_text("   ")
        with self.assertRaises(AuditInputError):
            parse_csv_text(self.HEADER + "\n")

    def test_unreadable_money_makes_reconciliation_incomplete(self):
        rows = [{"InvoiceNo": "1", "StockCode": "A", "Description": "x",
                 "Quantity": "two", "InvoiceDate": "2026-12-01",
                 "UnitPrice": "5", "CustomerID": "1", "Country": "UK"}]
        reconciled = reconciliation(audit_rows(rows))
        self.assertEqual(reconciled["status"], "incomplete")
        self.assertEqual(reconciled["difference"], Decimal("0.00"))

    def test_money_is_decimal_exact(self):
        # 0.1-style prices drift in float; cents must not.
        rows = [{"InvoiceNo": str(i), "StockCode": "A", "Description": "x",
                 "Quantity": "3", "InvoiceDate": "2026-12-01",
                 "UnitPrice": "0.10", "CustomerID": "1", "Country": "UK"}
                for i in range(10)]
        sales = sales_summary(audit_rows(rows)["clean"])
        self.assertEqual(sales["revenue"], Decimal("3.00"))

    def test_export_neutralises_formula_injection(self):
        from audit import clean_csv, quarantine_csv
        row = {"InvoiceNo": "1", "StockCode": "A",
               "Description": "=cmd|' /C calc'!A0", "Quantity": "1",
               "InvoiceDate": "2026-12-01", "UnitPrice": "5",
               "CustomerID": "1", "Country": "UK"}
        result = audit_rows([row])
        self.assertIn("'=cmd", clean_csv(result))
        self.assertIn("source_row", quarantine_csv(
            {"quarantined": [{"row": row, "reasons": ["x"], "source_row": 2}]}))

    def test_every_row_accounted_for_and_order_independent_totals(self):
        import random
        rows = read_rows(FIXTURE) * 5
        shuffled = rows[:]
        random.Random(7).shuffle(shuffled)
        first, second = audit_rows(rows), audit_rows(shuffled)
        for result in (first, second):
            self.assertEqual(
                len(result["clean"]) + len(result["quarantined"]), 50)
        self.assertEqual(reconciliation(first)["raw_revenue"],
                         reconciliation(second)["raw_revenue"])

    def test_month_and_country_rollups_use_clean_rows(self):
        from audit import revenue_by_country, revenue_by_month
        result = audit_rows(read_rows(FIXTURE))
        self.assertEqual(revenue_by_month(result["clean"]),
                         [{"month": "2010-12", "revenue": Decimal("62.04")}])
        self.assertEqual(revenue_by_country(result["clean"])[0]["revenue"],
                         Decimal("62.04"))
