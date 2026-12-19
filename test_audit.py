import csv
import io
import json
import os
import random
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal

from audit import (
    REASON_LABELS,
    audit_rows,
    clean_csv,
    count_reasons,
    customer_rfm,
    customer_totals,
    format_customer_rfm,
    format_reconciliation,
    format_sales_summary,
    format_product_totals,
    format_summary,
    parse_csv_text,
    product_totals,
    quarantine_csv,
    read_date,
    read_decimal,
    read_rows,
    reconciliation,
    revenue_by_country,
    revenue_by_month,
    rfm_segments,
    row_revenue,
    sales_summary,
    score_by_rank,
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
        # A £ price is a readable price now; that row is held back
        # for its missing invoice, customer and date instead.
        self.assertNotIn("unreadable_price", counts)
        self.assertEqual(counts["missing_invoice"], 1)
        self.assertEqual(counts["unreadable_date"], 2)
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


HEADER = ("InvoiceNo,StockCode,Description,Quantity,InvoiceDate,"
          "UnitPrice,CustomerID,Country")


def make_row(**overrides):
    row = {"InvoiceNo": "1001", "StockCode": "A1", "Description": "Lantern",
           "Quantity": "2", "InvoiceDate": "2026-12-01",
           "UnitPrice": "5.00", "CustomerID": "17850", "Country": "UK"}
    row.update(overrides)
    return row


class ReadDecimalTests(unittest.TestCase):
    def test_currency_at_either_end(self):
        for text, expected in [
                ("£3", "3"), ("3£", "3"), ("$1,234.56", "1234.56"),
                ("1.234,56 €", "1234.56"), ("€12,50", "12.50"),
                ("-£5", "-5"), ("£-5", "-5"), ("5 €", "5")]:
            self.assertEqual(read_decimal(text), Decimal(expected), text)

    def test_thousands_separators_must_be_real_groups(self):
        self.assertEqual(read_decimal("1,234,567.89"), Decimal("1234567.89"))
        self.assertEqual(read_decimal("1.234.567,89"), Decimal("1234567.89"))
        self.assertEqual(read_decimal("1 234,56"), Decimal("1234.56"))
        self.assertEqual(read_decimal("12,34,567"), Decimal("1234567"))
        # A mistyped grouping is unreadable, not quietly joined up.
        self.assertIsNone(read_decimal("12,34,56"))
        self.assertIsNone(read_decimal("12 34"))
        self.assertIsNone(read_decimal("1,23.45"))

    def test_decimal_comma_only_when_unambiguous(self):
        self.assertEqual(read_decimal("12,50"), Decimal("12.50"))
        self.assertEqual(read_decimal("1.234,56"), Decimal("1234.56"))
        self.assertEqual(read_decimal("0,123"), Decimal("0.123"))
        self.assertEqual(read_decimal("1234,567"), Decimal("1234.567"))
        # The ambiguous one keeps its long-standing reading.
        self.assertEqual(read_decimal("1,234"), Decimal("1234"))

    def test_decimal_comma_in_semicolon_and_quoted_comma_files(self):
        semicolon = parse_csv_text(
            HEADER.replace(",", ";") + "\n"
            "1;A1;Lantern;2;2026-12-01;12,50;17850;UK\n")
        result = audit_rows(semicolon)
        self.assertEqual(len(result["clean"]), 1)
        self.assertEqual(sales_summary(result["clean"])["revenue"],
                         Decimal("25.00"))
        quoted = parse_csv_text(
            HEADER + '\n1,A1,Lantern,2,2026-12-01,"12,50",17850,UK\n')
        self.assertEqual(len(audit_rows(quoted)["clean"]), 1)
        # Unquoted in a comma file it is an extra field, not a price.
        unquoted = parse_csv_text(
            HEADER + "\n1,A1,Lantern,2,2026-12-01,12,50,17850,UK\n")
        held = audit_rows(unquoted)["quarantined"]
        self.assertEqual(held[0]["reasons"], ["partial_row"])

    def test_parentheses_mean_negative(self):
        self.assertEqual(read_decimal("(12.50)"), Decimal("-12.50"))
        self.assertEqual(read_decimal("(£12,50)"), Decimal("-12.50"))
        self.assertIsNone(read_decimal("(-12.50)"))
        self.assertIsNone(read_decimal("(12.50"))

    def test_absurd_magnitudes_are_unreadable_not_crashes(self):
        self.assertEqual(read_decimal("1e15"), Decimal("1e15"))
        self.assertIsNone(read_decimal("1000000000000001"))
        self.assertIsNone(read_decimal("1e999"))
        self.assertIsNone(read_decimal("9" * 100))
        result = audit_rows([make_row(UnitPrice="1e999")])
        self.assertEqual(result["quarantined"][0]["reasons"],
                         ["unreadable_price"])
        self.assertEqual(reconciliation(result)["status"], "incomplete")

    def test_readable_sides_can_still_overflow_the_product(self):
        row = make_row(Quantity="1e15", UnitPrice="1e15")
        self.assertIsNone(row_revenue(row))
        reconciled = reconciliation(audit_rows([row]))
        self.assertEqual(reconciled["unreadable_rows"], 1)
        self.assertEqual(reconciled["status"], "incomplete")

    def test_other_unreadable_shapes(self):
        for text in ["", " ", None, "two", "£", "£$5", "5££", "--5",
                     "1_000", "NaN", "Infinity", "1,5e3"]:
            self.assertIsNone(read_decimal(text), text)

    def test_repeated_values_come_from_the_cache(self):
        # Identity, not just equality, shows the second read was cached.
        self.assertIs(read_decimal("£9.97"), read_decimal("£9.97"))
        self.assertIs(read_date("2026-12-03"), read_date("2026-12-03"))


class ReadDateTests(unittest.TestCase):
    def test_new_date_shapes(self):
        cases = {
            "2026-12-01T10:30": (2026, 12, 1, 10, 30),
            "2026-12-01T10:30:45": (2026, 12, 1, 10, 30),
            "2026-12-01T10:30:45.5": (2026, 12, 1, 10, 30),
            "01-Dec-2026": (2026, 12, 1, 0, 0),
            "1-Dec-2026 09:15": (2026, 12, 1, 9, 15),
            "2026/12/01": (2026, 12, 1, 0, 0),
            "2026/12/01 09:15": (2026, 12, 1, 9, 15),
        }
        for text, expected in cases.items():
            parsed = read_date(text)
            self.assertEqual(
                (parsed.year, parsed.month, parsed.day,
                 parsed.hour, parsed.minute), expected, text)

    def test_timezone_offset_keeps_the_date_as_written(self):
        # Applying the offset would move this into December; the
        # invoice day is the day that counts for the month rollup.
        parsed = read_date("2026-11-30T23:30:00-05:00")
        self.assertEqual((parsed.month, parsed.day), (11, 30))
        self.assertIsNone(parsed.tzinfo)
        self.assertEqual(read_date("2026-12-01T10:30:00+05:00").day, 1)
        self.assertEqual(read_date("2026-12-01T10:30:00Z").day, 1)
        self.assertEqual(read_date("2026-12-01 10:30+0500").day, 1)

    def test_ambiguous_slash_dates_stay_month_first(self):
        self.assertEqual(read_date("01/02/2026").month, 1)
        self.assertEqual(read_date("01/02/2026").day, 2)
        # Day-first is reached only when month-first is impossible.
        self.assertEqual(read_date("13/02/2026").month, 2)
        self.assertEqual(read_date("13/02/2026").day, 13)


class CancellationPartialAndDuplicateTests(unittest.TestCase):
    def test_only_c_followed_by_a_digit_is_a_cancellation(self):
        self.assertEqual(len(audit_rows(
            [make_row(InvoiceNo="CUST-1")])["clean"]), 1)
        self.assertEqual(len(audit_rows(
            [make_row(InvoiceNo="C-123")])["clean"]), 1)
        held = audit_rows([make_row(InvoiceNo="CUST-1", Quantity="-1")])
        self.assertEqual(held["quarantined"][0]["reasons"],
                         ["negative_quantity"])
        for invoice in ("C536379", "c536379"):
            held = audit_rows([make_row(InvoiceNo=invoice, Quantity="-2")])
            self.assertEqual(held["quarantined"][0]["reasons"],
                             ["cancellation"], invoice)

    def test_extra_and_missing_fields_are_partial_rows(self):
        extra = parse_csv_text(
            HEADER + "\n1001,A1,Lantern,2,2026-12-01,5.00,17850,UK,SURPLUS\n")
        result = audit_rows(extra)
        self.assertEqual(result["quarantined"][0]["reasons"], ["partial_row"])
        # The surplus value survives the audit instead of vanishing.
        self.assertEqual(result["quarantined"][0]["row"]["_extra_fields"],
                         ["SURPLUS"])
        self.assertEqual(REASON_LABELS["partial_row"],
                         "Row has missing or extra fields")

        short = parse_csv_text(
            HEADER + "\n1001,A1,Lantern,2,2026-12-01,5.00,17850\n")
        self.assertEqual(audit_rows(short)["quarantined"][0]["reasons"],
                         ["partial_row"])
        # A present-but-empty last field is not a partial row.
        empty_last = parse_csv_text(
            HEADER + "\n1001,A1,Lantern,2,2026-12-01,5.00,17850,\n")
        self.assertEqual(len(audit_rows(empty_last)["clean"]), 1)

    def test_partial_rows_still_export(self):
        rows = parse_csv_text(
            HEADER + "\n1001,A1,Lantern,2,2026-12-01,5.00,17850,UK,SURPLUS\n"
            "1002,A1,Lantern,1,2026-12-01,5.00,17850,UK\n")
        result = audit_rows(rows)
        exported = list(csv.DictReader(io.StringIO(quarantine_csv(result))))
        self.assertEqual(len(exported), 1)
        self.assertEqual(exported[0]["reasons"], "partial_row")
        self.assertEqual(exported[0]["InvoiceNo"], "1001")
        clean = list(csv.DictReader(io.StringIO(clean_csv(result))))
        self.assertEqual([row["InvoiceNo"] for row in clean], ["1002"])

    def test_duplicate_ignores_spacing_and_customer_dot_zero(self):
        rows = [make_row(),
                make_row(InvoiceNo=" 1001 ", Description="  Lantern ",
                         CustomerID="17850.0")]
        result = audit_rows(rows)
        self.assertEqual(len(result["clean"]), 1)
        self.assertEqual(result["quarantined"][0]["reasons"],
                         ["exact_duplicate"])

    def test_duplicate_stays_exact_otherwise(self):
        # 2.0 is not 2, and letter case counts: neither is a duplicate.
        for changed in ({"Quantity": "2.0"}, {"Description": "lantern"},
                        {"UnitPrice": "5.0"}):
            result = audit_rows([make_row(), make_row(**changed)])
            self.assertEqual(len(result["clean"]), 2, changed)

    def test_partial_row_is_not_a_duplicate_of_a_whole_row(self):
        whole = parse_csv_text(
            HEADER + "\n1001,A1,Lantern,2,2026-12-01,5.00,17850,\n")
        short = parse_csv_text(
            HEADER + "\n1001,A1,Lantern,2,2026-12-01,5.00,17850\n")
        result = audit_rows(whole + short)
        self.assertEqual(len(result["clean"]), 1)
        self.assertEqual(result["quarantined"][0]["reasons"], ["partial_row"])


class ScoreByRankTests(unittest.TestCase):
    @staticmethod
    def brute_force(values, higher_is_better):
        if len(set(values)) <= 1:
            return {value: 3 for value in set(values)}
        scores = {}
        for value in set(values):
            worse = sum(1 for other in values
                        if (other < value if higher_is_better
                            else other > value))
            scores[value] = 1 + round(4 * worse / max(len(values) - 1, 1))
        return scores

    def test_matches_brute_force_on_random_values(self):
        rng = random.Random(20261219)
        for size in (0, 1, 2, 5, 50, 300):
            for _ in range(20):
                # A small range forces the ties that ranking must share.
                values = [rng.randint(0, 6) for _ in range(size)]
                for higher in (True, False):
                    self.assertEqual(
                        score_by_rank(values, higher),
                        self.brute_force(values, higher),
                        (values, higher))


class RandomRowsInvariantTests(unittest.TestCase):
    @staticmethod
    def random_rows(seed, count=300):
        rng = random.Random(seed)
        rows = []
        for index in range(count):
            if rows and rng.random() < 0.1:
                rows.append(dict(rng.choice(rows)))  # exact duplicate
                continue
            row = make_row(
                InvoiceNo=rng.choice(
                    [str(1000 + index), "C" + str(1000 + index),
                     "CUST-" + str(index), ""]),
                StockCode=rng.choice(["A1", "B2", "71053"]),
                Quantity=rng.choice(
                    ["1", "2", "3", "0", "-1", "2.0", "", "two"]),
                InvoiceDate=rng.choice(
                    ["2026-11-15", "2026-12-01T10:00+05:00",
                     "01-Dec-2026", "2026/12/02", "", "not-a-date"]),
                UnitPrice=rng.choice(
                    ["0.10", "2.55", "0", "-1.00", "£3.50", "12,50",
                     "", "bad"]),
                CustomerID=rng.choice(
                    ["17850", "17850.0", "13047", "14646", "", " 13047 "]),
                Country=rng.choice(["UK", "France", ""]),
            )
            if rng.random() < 0.05:
                row["_partial_row"] = True
                row["_extra_fields"] = ["SURPLUS"]
            rows.append(row)
        return rows

    def test_invariants_hold_for_seeded_random_rows(self):
        for seed in (1, 7, 42, 2026, 9999):
            with self.subTest(seed=seed):
                rows = self.random_rows(seed)
                result = audit_rows(rows)
                clean, held = result["clean"], result["quarantined"]

                # Every row lands exactly once, held rows say why.
                self.assertEqual(len(clean) + len(held), len(rows))
                for item in held:
                    self.assertTrue(item["reasons"])
                    self.assertLessEqual(set(item["reasons"]),
                                         set(REASON_LABELS))
                # Clean rows stay clean on their own.
                self.assertEqual(
                    len(audit_rows(clean)["clean"]), len(clean))

                reconciled = reconciliation(result)
                self.assertEqual(reconciled["difference"], Decimal("0.00"))
                self.assertEqual(
                    reconciled["raw_revenue"],
                    reconciled["clean_revenue"]
                    + reconciled["held_back_revenue"])
                unreadable = sum(1 for row in rows
                                 if row_revenue(row) is None)
                self.assertEqual(reconciled["unreadable_rows"], unreadable)
                self.assertEqual(
                    reconciled["status"],
                    "incomplete" if unreadable else "balanced")

                clean_revenue = reconciled["clean_revenue"]
                self.assertEqual(sales_summary(clean)["revenue"],
                                 clean_revenue)
                # Each rollup is a different grouping of the same
                # clean money, so each must sum back to it.
                self.assertEqual(
                    sum(p["revenue"] for p in product_totals(clean)),
                    clean_revenue)
                self.assertEqual(
                    sum(c["revenue"] for c in customer_totals(clean)),
                    clean_revenue)
                self.assertEqual(
                    sum(m["revenue"] for m in revenue_by_month(clean)),
                    clean_revenue)
                self.assertEqual(
                    sum(c["revenue"] for c in revenue_by_country(clean)),
                    clean_revenue)
                rfm = customer_rfm(clean)
                self.assertEqual(sum(r["monetary"] for r in rfm),
                                 clean_revenue)
                if rfm and all(r["segment"] for r in rfm):
                    segments = rfm_segments(rfm)
                    self.assertEqual(
                        sum(s["revenue"] for s in segments), clean_revenue)
                    self.assertEqual(
                        sum(s["customers"] for s in segments), len(rfm))

                exported_clean = list(csv.DictReader(
                    io.StringIO(clean_csv(result))))
                exported_held = list(csv.DictReader(
                    io.StringIO(quarantine_csv(result))))
                self.assertEqual(len(exported_clean), len(clean))
                self.assertEqual(len(exported_held), len(held))


class CliTests(unittest.TestCase):
    AUDIT_PY = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "audit.py")

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, self.AUDIT_PY, *args],
            capture_output=True, text=True, timeout=60)

    @staticmethod
    def write(folder, name, text):
        path = os.path.join(folder, name)
        with open(path, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        return path

    def test_exit_zero_and_output_files(self):
        with tempfile.TemporaryDirectory() as folder:
            sales = self.write(folder, "sales.csv", HEADER + "\n"
                               "1001,A1,Lantern,2,2026-12-01,5.00,17850,UK\n"
                               "C1002,A1,Lantern,-1,2026-12-01,5.00,17850,UK\n")
            quarantine = os.path.join(folder, "held.csv")
            clean = os.path.join(folder, "clean.csv")
            report = os.path.join(folder, "report.json")
            run = self.run_cli(sales, quarantine,
                               "--clean", clean, "--report", report)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn("Total rows: 2", run.stdout)
            with open(quarantine, newline="", encoding="utf-8") as handle:
                held = list(csv.DictReader(handle))
            self.assertEqual([row["reasons"] for row in held],
                             ["cancellation"])
            with open(clean, newline="", encoding="utf-8") as handle:
                self.assertEqual(len(list(csv.DictReader(handle))), 1)
            with open(report, encoding="utf-8") as handle:
                self.assertEqual(json.load(handle)["clean_sales"]["revenue"],
                                 "10.00")

    def test_exit_two_when_the_file_cannot_be_audited(self):
        with tempfile.TemporaryDirectory() as folder:
            missing = self.run_cli(os.path.join(folder, "nope.csv"))
            self.assertEqual(missing.returncode, 2)
            self.assertIn("Cannot audit this file", missing.stdout)
            bad = self.write(folder, "bad.csv", "InvoiceNo,Quantity\n1,2\n")
            run = self.run_cli(bad)
            self.assertEqual(run.returncode, 2)
            self.assertIn("Missing required column", run.stdout)

    def test_exit_three_when_money_cannot_be_read(self):
        with tempfile.TemporaryDirectory() as folder:
            sales = self.write(folder, "sales.csv", HEADER + "\n"
                               "1001,A1,Lantern,2,2026-12-01,bad,17850,UK\n")
            quarantine = os.path.join(folder, "held.csv")
            run = self.run_cli(sales, quarantine)
            self.assertEqual(run.returncode, 3, run.stderr)
            self.assertIn("incomplete", run.stdout)
            with open(quarantine, encoding="utf-8") as handle:
                self.assertIn("unreadable_price", handle.read())


class UciGoldenTests(unittest.TestCase):
    DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")

    def test_aggregates_are_internally_consistent(self):
        with open(os.path.join(self.DATA, "uci-aggregates.json"),
                  encoding="utf-8") as handle:
            aggregates = json.load(handle)
        rows = aggregates["rows"]
        self.assertEqual(rows["clean_rows"] + rows["quarantined_rows"],
                         rows["total_rows"])
        reconciled = aggregates["reconciliation"]
        clean = Decimal(reconciled["clean_revenue"])
        self.assertEqual(clean + Decimal(reconciled["held_back_revenue"]),
                         Decimal(reconciled["raw_revenue"]))
        self.assertEqual(Decimal(reconciled["difference"]), Decimal("0.00"))
        self.assertEqual(
            sum(Decimal(month["revenue"])
                for month in aggregates["revenue_by_month"]), clean)
        segments = aggregates["rfm_segments"]
        self.assertEqual(
            sum(Decimal(segment["revenue"]) for segment in segments), clean)
        self.assertEqual(
            sum(segment["customers"] for segment in segments),
            int(aggregates["clean_sales"]["customers"]))

    def test_sample_audits_cleanly_with_partition_invariant(self):
        rows = read_rows(os.path.join(self.DATA, "uci-sample.csv"))
        result = audit_rows(rows)
        self.assertEqual(
            len(result["clean"]) + len(result["quarantined"]), len(rows))
        # The sample is well-formed, so the new partial-row rule
        # must not move any of its rows.
        self.assertNotIn("partial_row",
                         count_reasons(result["quarantined"]))
        reconciled = reconciliation(result)
        self.assertEqual(reconciled["difference"], Decimal("0.00"))
        self.assertEqual(
            reconciled["raw_revenue"],
            reconciled["clean_revenue"] + reconciled["held_back_revenue"])
        self.assertEqual(
            sum(p["revenue"] for p in product_totals(result["clean"])),
            reconciled["clean_revenue"])
        self.assertEqual(
            sum(c["revenue"] for c in customer_totals(result["clean"])),
            reconciled["clean_revenue"])
        self.assertEqual(
            sum(m["revenue"] for m in revenue_by_month(result["clean"])),
            reconciled["clean_revenue"])


if __name__ == "__main__":
    unittest.main()
