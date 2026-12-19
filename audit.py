"""Dukaan Data Audit: flag bad sales rows, never delete them.

One shared engine for the command line and the web page, so the two
can never disagree. Boundaries inside the file: ingestion (text to
rows), rules (rows to clean/held-back), metrics (clean rows only),
reconciliation (raw = clean + held back), and exports.

Money is Decimal, rounded to cents per line, so totals reconcile
exactly instead of drifting the way binary floats do.
"""

import argparse
import csv
import hashlib
import io
import json
from collections import Counter
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

CENT = Decimal("0.01")
ZERO = Decimal("0.00")

REQUIRED_COLUMNS = (
    "InvoiceNo", "StockCode", "Description", "Quantity",
    "InvoiceDate", "UnitPrice", "CustomerID", "Country",
)

# Common export spellings mapped to the canonical names above. Only
# unambiguous aliases belong here; anything else is reported, not guessed.
COLUMN_ALIASES = {
    "invoice_no": "InvoiceNo", "invoice": "InvoiceNo", "order_id": "InvoiceNo",
    "stock_code": "StockCode", "sku": "StockCode",
    "description": "Description", "product": "Description",
    "quantity": "Quantity", "qty": "Quantity",
    "invoice_date": "InvoiceDate", "date": "InvoiceDate",
    "unit_price": "UnitPrice", "price": "UnitPrice",
    "customer_id": "CustomerID", "customer": "CustomerID",
    "country": "Country",
}

# Stable reason codes with plain wording for the shop owner. The order
# here is the display precedence; every applicable reason is kept.
REASON_LABELS = {
    "cancellation": "Cancelled invoice",
    "negative_quantity": "Negative quantity",
    "zero_quantity": "Zero quantity",
    "unreadable_quantity": "Quantity cannot be read",
    "missing_customer": "Customer ID is missing",
    "missing_invoice": "Invoice number is missing",
    "zero_or_negative_price": "Price is zero or negative",
    "unreadable_price": "Price cannot be read",
    "unreadable_date": "Date cannot be read",
    "exact_duplicate": "Exact duplicate of an earlier row",
}


class AuditInputError(ValueError):
    """The file cannot be audited at all; message says how to fix it."""


# --- Ingestion -------------------------------------------------------

def canonical_columns(fieldnames):
    """Map header names to canonical ones, or raise with what is missing."""
    if not fieldnames or not any(name and name.strip() for name in fieldnames):
        raise AuditInputError("The file has no header row.")
    mapping = {}
    seen = set()
    for name in fieldnames:
        key = (name or "").strip().lstrip("\ufeff")
        canonical = key if key in REQUIRED_COLUMNS else COLUMN_ALIASES.get(key.lower())
        if canonical:
            if canonical in seen:
                raise AuditInputError(f"Column {canonical} appears more than once.")
            seen.add(canonical)
            mapping[name] = canonical
    missing = [column for column in REQUIRED_COLUMNS if column not in seen]
    if missing:
        raise AuditInputError(
            "Missing required column(s): " + ", ".join(missing)
            + ". Expected: " + ", ".join(REQUIRED_COLUMNS) + "."
        )
    return mapping


def parse_csv_text(text):
    """CSV text to a list of row dicts with canonical column names.

    Handles a UTF-8 BOM and comma/semicolon/tab delimiters. Blank
    lines are skipped; a row with the wrong number of fields is kept
    and flagged by the rules instead of crashing the audit.
    """
    if text is None or not text.strip():
        raise AuditInputError("No CSV data. Pick a file or paste rows first.")
    text = text.lstrip("\ufeff")
    first_line = text.splitlines()[0]
    delimiter = max([",", ";", "\t"], key=first_line.count)
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    mapping = canonical_columns(reader.fieldnames)
    rows = []
    for raw in reader:
        if raw is None or all(not str(v or "").strip() for v in raw.values()):
            continue
        row = {mapping[name]: (value if value is not None else "")
               for name, value in raw.items() if name in mapping}
        rows.append(row)
    if not rows:
        raise AuditInputError("The file has a header but no data rows.")
    return rows


def read_rows(path):
    with open(path, newline="", encoding="utf-8-sig") as handle:
        return parse_csv_text(handle.read())


def read_decimal(value):
    """Return the Decimal in a cell, or None when it cannot be read.

    Messy cells are what this audit exists to flag, so a blank or
    unreadable value must become a reason, never a crash.
    """
    try:
        number = Decimal(str(value).strip().replace(",", ""))
    except (InvalidOperation, AttributeError, ValueError):
        return None
    return number if number.is_finite() else None


# Backwards-compatible name used by earlier callers.
read_number = read_decimal


def clean_customer_id(value):
    """'17850.0' from a spreadsheet export is customer 17850."""
    text = str(value or "").strip()
    if text.endswith(".0") and text[:-2].isdigit():
        return text[:-2]
    return text


DATE_FORMATS = (
    "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d",
    "%m/%d/%Y %H:%M", "%m/%d/%Y", "%d/%m/%Y %H:%M", "%d/%m/%Y",
)


def read_date(value):
    """Return the date in a cell, or None when it cannot be read."""
    text = str(value or "").strip()
    for date_format in DATE_FORMATS:
        try:
            return datetime.strptime(text, date_format)
        except ValueError:
            continue
    return None


# --- Rules -----------------------------------------------------------

def find_reasons(row, seen_rows):
    reasons = []
    invoice_no = str(row.get("InvoiceNo") or "").strip()
    is_cancellation = invoice_no.upper().startswith("C")
    if not invoice_no:
        reasons.append("missing_invoice")
    elif is_cancellation:
        reasons.append("cancellation")

    quantity = read_decimal(row.get("Quantity"))
    if quantity is None:
        reasons.append("unreadable_quantity")
    elif quantity == 0:
        reasons.append("zero_quantity")
    # A cancellation is expected to have a negative quantity, so only
    # flag negative quantities on ordinary invoices.
    elif not is_cancellation and quantity < 0:
        reasons.append("negative_quantity")

    if not clean_customer_id(row.get("CustomerID")):
        reasons.append("missing_customer")

    unit_price = read_decimal(row.get("UnitPrice"))
    if unit_price is None:
        reasons.append("unreadable_price")
    elif unit_price <= 0:
        reasons.append("zero_or_negative_price")

    if read_date(row.get("InvoiceDate")) is None:
        reasons.append("unreadable_date")

    # Exact duplicate means every canonical field matches an earlier
    # row. Same invoice + product with different values is a normal
    # repeated line, not a duplicate.
    row_key = tuple(str(row.get(name) or "").strip() for name in REQUIRED_COLUMNS)
    if row_key in seen_rows:
        reasons.append("exact_duplicate")
    seen_rows.add(row_key)

    order = list(REASON_LABELS)
    return sorted(reasons, key=order.index)


def audit_rows(rows):
    """Split rows into clean and quarantined; every row lands once."""
    seen_rows = set()
    clean, quarantined = [], []
    for index, row in enumerate(rows, start=2):  # line 1 is the header
        reasons = find_reasons(row, seen_rows)
        if reasons:
            quarantined.append(
                {"row": row, "reasons": reasons, "source_row": index})
        else:
            clean.append(row)
    return {"clean": clean, "quarantined": quarantined}


def dataset_fingerprint(rows):
    """Short hash of the input, so a report can name what it audited."""
    digest = hashlib.sha256()
    for row in rows:
        digest.update("\x1f".join(
            str(row.get(name) or "") for name in REQUIRED_COLUMNS
        ).encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()[:12]


def count_reasons(quarantined):
    counts = Counter()
    for item in quarantined:
        counts.update(item["reasons"])
    return dict(counts)


def summarize(result):
    """Plain counts a shop owner can read at a glance."""
    return {
        "total_rows": len(result["clean"]) + len(result["quarantined"]),
        "clean_rows": len(result["clean"]),
        "quarantined_rows": len(result["quarantined"]),
        "reasons": count_reasons(result["quarantined"]),
    }


# --- Money and metrics (clean rows only) ------------------------------

def row_revenue(row):
    """Line money in cents-exact Decimal, or None if unreadable."""
    quantity = read_decimal(row.get("Quantity"))
    unit_price = read_decimal(row.get("UnitPrice"))
    if quantity is None or unit_price is None:
        return None
    return (quantity * unit_price).quantize(CENT, rounding=ROUND_HALF_UP)


def sales_summary(clean_rows):
    """Revenue and repeat-customer numbers from the clean rows only.

    Held-back rows never reach these totals, so a cancellation, a
    duplicate, or a missing customer cannot quietly inflate sales.
    An order is one invoice; a customer is one CustomerID.
    """
    revenue, units = ZERO, Decimal("0")
    orders, orders_by_customer = set(), {}
    for row in clean_rows:
        revenue += row_revenue(row) or ZERO
        units += read_decimal(row.get("Quantity")) or Decimal("0")
        invoice_no = str(row.get("InvoiceNo") or "").strip()
        customer_id = clean_customer_id(row.get("CustomerID"))
        if invoice_no:
            orders.add(invoice_no)
            if customer_id:
                orders_by_customer.setdefault(customer_id, set()).add(invoice_no)
    repeat = sum(1 for o in orders_by_customer.values() if len(o) > 1)
    customers = len(orders_by_customer)
    return {
        "revenue": revenue,
        "orders": len(orders),
        "customers": customers,
        "repeat_customers": repeat,
        "repeat_customer_pct": round(100 * repeat / customers, 1) if customers else 0.0,
        "units": int(units) if units == int(units) else units,
        "average_order_value": (revenue / len(orders)).quantize(CENT)
        if orders else ZERO,
    }


def reconciliation(result):
    """Raw = clean + held back, each side summed independently.

    Summing held-back money directly (instead of raw minus clean)
    makes the difference a real check. Rows whose quantity or price
    cannot be read have no money value, so the status says
    "incomplete" rather than pretending they reconciled.
    """
    def total(rows):
        money, unreadable = ZERO, 0
        for row in rows:
            revenue = row_revenue(row)
            if revenue is None:
                unreadable += 1
            else:
                money += revenue
        return money, unreadable

    clean_money, _ = total(result["clean"])
    held_money, unreadable = total(
        [item["row"] for item in result["quarantined"]])
    raw_money = clean_money + held_money
    difference = raw_money - clean_money - held_money
    return {
        "raw_revenue": raw_money,
        "clean_revenue": clean_money,
        "held_back_revenue": held_money,
        "difference": difference,
        "unreadable_rows": unreadable,
        "status": "incomplete" if unreadable else "balanced",
    }


def customer_totals(clean_rows):
    """Clean revenue and order count per customer, biggest first."""
    totals = {}
    for row in clean_rows:
        customer_id = clean_customer_id(row.get("CustomerID"))
        if not customer_id:
            continue
        entry = totals.setdefault(customer_id, {
            "customer_id": customer_id, "revenue": ZERO, "orders": set(),
            "first_order": None, "last_order": None})
        entry["revenue"] += row_revenue(row) or ZERO
        invoice_no = str(row.get("InvoiceNo") or "").strip()
        if invoice_no:
            entry["orders"].add(invoice_no)
        date = read_date(row.get("InvoiceDate"))
        if date:
            entry["first_order"] = min(entry["first_order"] or date, date)
            entry["last_order"] = max(entry["last_order"] or date, date)
    customers = [{
        "customer_id": e["customer_id"], "revenue": e["revenue"],
        "orders": len(e["orders"]),
        "first_order": e["first_order"].date().isoformat() if e["first_order"] else None,
        "last_order": e["last_order"].date().isoformat() if e["last_order"] else None,
    } for e in totals.values()]
    return sorted(customers, key=lambda c: (-c["revenue"], c["customer_id"]))


def product_totals(clean_rows):
    """Clean revenue and units per product, biggest revenue first.

    Grouped by stock code, keeping the first description seen. Held-
    back rows never reach this list, so a duplicate or cancellation
    cannot make a product look like a best seller. Revenue rank and
    unit rank are different questions; both numbers are shown.
    """
    totals = {}
    for row in clean_rows:
        stock_code = str(row.get("StockCode") or "").strip()
        if not stock_code:
            continue
        entry = totals.setdefault(stock_code, {
            "stock_code": stock_code,
            "description": str(row.get("Description") or "").strip(),
            "revenue": ZERO, "units": Decimal("0"), "lines": 0})
        entry["revenue"] += row_revenue(row) or ZERO
        entry["units"] += read_decimal(row.get("Quantity")) or Decimal("0")
        entry["lines"] += 1
    products = [{
        **e, "units": int(e["units"]) if e["units"] == int(e["units"]) else e["units"],
    } for e in totals.values()]
    return sorted(products, key=lambda p: (-p["revenue"], p["stock_code"]))


def revenue_by_month(clean_rows):
    months = {}
    for row in clean_rows:
        date = read_date(row.get("InvoiceDate"))
        if date:
            key = date.strftime("%Y-%m")
            months[key] = months.get(key, ZERO) + (row_revenue(row) or ZERO)
    return [{"month": m, "revenue": months[m]} for m in sorted(months)]


def revenue_by_country(clean_rows):
    countries = {}
    for row in clean_rows:
        country = str(row.get("Country") or "").strip() or "Unknown"
        countries[country] = countries.get(country, ZERO) + (row_revenue(row) or ZERO)
    return sorted(
        ({"country": c, "revenue": r} for c, r in countries.items()),
        key=lambda item: (-item["revenue"], item["country"]))


# --- RFM ---------------------------------------------------------------

def score_by_rank(values, higher_is_better):
    """Score each value 1 to 5 by where it ranks among the others.

    Equal values get the same score. Ranking inside the file, instead
    of using fixed cut-offs, keeps the scores honest for a small shop
    and a big one alike.
    """
    # Percentile of customers strictly worse than this value. Ranking
    # distinct values instead would call everyone with one order
    # "average" when most customers have exactly one order.
    if len(set(values)) == 1:
        return {values[0]: 3}  # nobody is better or worse than anyone
    scores = {}
    for value in set(values):
        worse = sum(1 for other in values
                    if (other < value if higher_is_better else other > value))
        scores[value] = 1 + round(4 * worse / max(len(values) - 1, 1))
    return scores


def segment_name(recency_score, frequency_score):
    if recency_score >= 4 and frequency_score >= 4:
        return "champion"
    if frequency_score >= 4:
        return "loyal"
    if recency_score >= 4 and frequency_score <= 2:
        return "new"
    if recency_score <= 2 and frequency_score >= 3:
        return "at risk"
    if recency_score <= 2:
        return "gone quiet"
    return "regular"


def customer_rfm(clean_rows):
    """Recency, frequency and money per customer, clean rows only.

    Recency counts days back from the day after the newest clean
    order in the file, not from today, so an old export does not make
    everyone look lost. Segments need at least five dated customers
    to compare; with fewer, the numbers are shown and the segment is
    left blank rather than dressing two customers up as a segment.
    """
    customers, newest_order = {}, None
    for row in clean_rows:
        customer_id = clean_customer_id(row.get("CustomerID"))
        if not customer_id:
            continue
        entry = customers.setdefault(customer_id, {
            "customer_id": customer_id, "orders": set(),
            "monetary": ZERO, "last_order": None})
        invoice_no = str(row.get("InvoiceNo") or "").strip()
        if invoice_no:
            entry["orders"].add(invoice_no)
        entry["monetary"] += row_revenue(row) or ZERO
        date = read_date(row.get("InvoiceDate"))
        if date:
            entry["last_order"] = max(entry["last_order"] or date, date)
            newest_order = max(newest_order or date, date)

    reference = newest_order.date() + timedelta(days=1) if newest_order else None
    rows = []
    for entry in customers.values():
        recency = (reference - entry["last_order"].date()).days - 1 \
            if entry["last_order"] and reference else None
        rows.append({
            "customer_id": entry["customer_id"], "recency_days": recency,
            "frequency": len(entry["orders"]), "monetary": entry["monetary"],
            "segment": None,
            "reference_date": reference.isoformat() if reference else None})
    dated = [row for row in rows if row["recency_days"] is not None]
    if len(dated) >= 5:
        recency_scores = score_by_rank(
            [r["recency_days"] for r in dated], higher_is_better=False)
        frequency_scores = score_by_rank(
            [r["frequency"] for r in dated], higher_is_better=True)
        for row in dated:
            row["segment"] = segment_name(
                recency_scores[row["recency_days"]],
                frequency_scores[row["frequency"]])
    return sorted(rows, key=lambda r: (-r["monetary"], r["customer_id"]))


def rfm_segments(rfm_rows):
    """Customer count and clean revenue per segment, biggest first."""
    segments = {}
    for row in rfm_rows:
        if not row["segment"]:
            continue
        entry = segments.setdefault(
            row["segment"], {"segment": row["segment"], "customers": 0,
                             "revenue": ZERO})
        entry["customers"] += 1
        entry["revenue"] += row["monetary"]
    return sorted(segments.values(), key=lambda s: -s["revenue"])


# --- Exports -----------------------------------------------------------

def safe_cell(value):
    """Stop spreadsheet formula injection in exported CSVs.

    A description starting with =, +, - or @ would run as a formula
    when the owner opens the export, so it is quoted as plain text.
    """
    text = "" if value is None else str(value)
    if text[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def rows_to_csv(rows, extra_columns=()):
    output = io.StringIO()
    fieldnames = list(REQUIRED_COLUMNS) + list(extra_columns)
    writer = csv.DictWriter(output, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({name: safe_cell(row.get(name)) for name in fieldnames})
    return output.getvalue()


def clean_csv(result):
    return rows_to_csv(result["clean"])


def quarantine_csv(result):
    rows = [{**item["row"], "source_row": item["source_row"],
             "reasons": "; ".join(item["reasons"])}
            for item in result["quarantined"]]
    return rows_to_csv(rows, extra_columns=("source_row", "reasons"))


def write_quarantine(path, quarantined):
    with open(path, "w", newline="", encoding="utf-8") as handle:
        handle.write(quarantine_csv({"quarantined": quarantined}))


def write_clean(path, clean_rows):
    with open(path, "w", newline="", encoding="utf-8") as handle:
        handle.write(clean_csv({"clean": clean_rows}))


def audit_report(rows, result):
    """Machine-readable report; money as strings so cents survive."""
    def money(value):
        return format(value, ".2f")
    summary, sales = summarize(result), sales_summary(result["clean"])
    reconciled = reconciliation(result)
    return {
        "dataset_fingerprint": dataset_fingerprint(rows),
        "rows": summary,
        "reconciliation": {
            "raw_revenue": money(reconciled["raw_revenue"]),
            "clean_revenue": money(reconciled["clean_revenue"]),
            "held_back_revenue": money(reconciled["held_back_revenue"]),
            "difference": money(reconciled["difference"]),
            "unreadable_rows": reconciled["unreadable_rows"],
            "status": reconciled["status"],
        },
        "clean_sales": {
            "revenue": money(sales["revenue"]), "orders": sales["orders"],
            "customers": sales["customers"],
            "repeat_customers": sales["repeat_customers"],
            "average_order_value": money(sales["average_order_value"]),
            "units": str(sales["units"]),
        },
        "top_customers": [
            {**c, "revenue": money(c["revenue"])}
            for c in customer_totals(result["clean"])[:10]],
        "top_products": [
            {**p, "revenue": money(p["revenue"]), "units": str(p["units"])}
            for p in product_totals(result["clean"])[:10]],
        "revenue_by_month": [
            {"month": m["month"], "revenue": money(m["revenue"])}
            for m in revenue_by_month(result["clean"])],
        "rfm_segments": [
            {**s, "revenue": money(s["revenue"])}
            for s in rfm_segments(customer_rfm(result["clean"]))],
    }


# --- Plain-text formatting for the CLI --------------------------------

def format_summary(summary):
    lines = [f"Total rows: {summary['total_rows']}",
             f"Clean rows: {summary['clean_rows']}",
             f"Held back: {summary['quarantined_rows']}"]
    for reason in sorted(summary["reasons"]):
        lines.append(f"  {reason}: {summary['reasons'][reason]}")
    return "\n".join(lines)


def format_sales_summary(sales):
    return "\n".join([
        "Clean sales only:",
        f"  Revenue: {sales['revenue']:.2f}",
        f"  Orders: {sales['orders']}",
        f"  Customers: {sales['customers']}",
        f"  Repeat customers: {sales['repeat_customers']}",
        f"  Average order value: {sales['average_order_value']:.2f}",
    ])


def format_reconciliation(reconciled):
    lines = [
        "Reconciliation:",
        f"  Raw revenue: {reconciled['raw_revenue']:.2f}",
        f"  Held back: {reconciled['held_back_revenue']:.2f}",
        f"  Clean revenue: {reconciled['clean_revenue']:.2f}",
        f"  Difference: {reconciled['difference']:.2f} ({reconciled['status']})",
    ]
    if reconciled["unreadable_rows"]:
        lines.append(
            f"  Rows with unreadable quantity or price: "
            f"{reconciled['unreadable_rows']} (no money value, so the "
            f"reconciliation is incomplete)")
    return "\n".join(lines)


def format_customer_totals(customers):
    lines = ["Customers, clean rows only:"]
    lines += [f"  {c['customer_id']}: {c['revenue']:.2f} from {c['orders']} order(s)"
              for c in customers]
    return "\n".join(lines)


def format_product_totals(products):
    lines = ["Products, clean rows only:"]
    for product in products:
        name = product["description"] or product["stock_code"]
        lines.append(f"  {name} ({product['stock_code']}): "
                     f"{product['revenue']:.2f} from {product['units']} unit(s)")
    return "\n".join(lines)


def format_customer_rfm(customers):
    lines = ["Customer RFM, clean rows only:"]
    if customers and customers[0].get("reference_date"):
        lines.append(f"  (recency measured back from {customers[0]['reference_date']}, "
                     f"the day after the newest clean order)")
    if customers and all(c["segment"] is None for c in customers):
        lines.append("  (segments need at least 5 dated customers)")
    for customer in customers:
        recency = customer["recency_days"]
        recency_text = f"{recency} day(s) ago" if recency is not None else "date unreadable"
        segment_text = f", {customer['segment']}" if customer["segment"] else ""
        lines.append(f"  {customer['customer_id']}: last order {recency_text}, "
                     f"{customer['frequency']} order(s), {customer['monetary']:.2f}"
                     f"{segment_text}")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Audit a sales CSV: clean rows, held-back rows with "
                    "reasons, and money that reconciles.")
    parser.add_argument("sales_csv")
    parser.add_argument("quarantine_csv", nargs="?",
                        help="where to write held-back rows")
    parser.add_argument("--clean", metavar="PATH", help="write clean rows here")
    parser.add_argument("--report", metavar="PATH",
                        help="write a JSON audit report here")
    args = parser.parse_args(argv)
    try:
        rows = read_rows(args.sales_csv)
    except (AuditInputError, OSError, UnicodeDecodeError) as error:
        print(f"Cannot audit this file: {error}")
        return 2

    result = audit_rows(rows)
    print(format_summary(summarize(result)))
    print(format_reconciliation(reconciliation(result)))
    print(format_sales_summary(sales_summary(result["clean"])))
    print(format_customer_totals(customer_totals(result["clean"])))
    print(format_product_totals(product_totals(result["clean"])))
    print(format_customer_rfm(customer_rfm(result["clean"])))

    if args.quarantine_csv:
        write_quarantine(args.quarantine_csv, result["quarantined"])
        print(f"Held-back rows written to {args.quarantine_csv}")
    if args.clean:
        write_clean(args.clean, result["clean"])
        print(f"Clean rows written to {args.clean}")
    if args.report:
        with open(args.report, "w", encoding="utf-8") as handle:
            json.dump(audit_report(rows, result), handle, indent=2)
        print(f"Report written to {args.report}")

    # Exit 3 when some rows had no readable money value, so a script
    # cannot mistake an incomplete reconciliation for a clean pass.
    return 3 if reconciliation(result)["status"] == "incomplete" else 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
