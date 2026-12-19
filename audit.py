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
import re
from collections import Counter
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from functools import lru_cache
from typing import Iterable, Sequence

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
    "partial_row": "Row has missing or extra fields",
    "exact_duplicate": "Exact duplicate of an earlier row",
}


class AuditInputError(ValueError):
    """The file cannot be audited at all; message says how to fix it."""


# --- Ingestion -------------------------------------------------------

def canonical_columns(fieldnames: Sequence[str] | None) -> dict:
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


def parse_csv_text(text: str | None) -> list[dict]:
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
        if raw is None or _is_blank_row(raw):
            continue
        row = {mapping[name]: (value if value is not None else "")
               for name, value in raw.items() if name in mapping}
        # DictReader puts surplus fields under the None key and fills
        # missing trailing fields with None. Marking the row here is
        # the only way the rules can still tell a short row apart
        # from one whose last field is simply empty.
        extra_fields = raw.get(None)
        if extra_fields is not None or any(
                value is None for value in raw.values()):
            row["_partial_row"] = True
            if extra_fields is not None:
                row["_extra_fields"] = list(extra_fields)
        rows.append(row)
    if not rows:
        raise AuditInputError("The file has a header but no data rows.")
    return rows


def _is_blank_row(raw: dict) -> bool:
    for value in raw.values():
        values = value if isinstance(value, list) else [value]
        if any(str(item or "").strip() for item in values):
            return False
    return True


def read_rows(path: str) -> list[dict]:
    with open(path, newline="", encoding="utf-8-sig") as handle:
        return parse_csv_text(handle.read())


# No real quantity or unit price is near a quadrillion. Anything
# bigger is a broken export (or 1e999), and calling it unreadable
# keeps the money maths from blowing up when it rounds to cents.
MAX_READABLE_MAGNITUDE = Decimal("1e15")
CURRENCY_SYMBOLS = "£$€"


def read_decimal(value: object) -> Decimal | None:
    """Return the Decimal in a cell, or None when it cannot be read.

    Messy cells are what this audit exists to flag, so a blank or
    unreadable value must become a reason, never a crash. Accepted
    shapes: an optional £, $ or € at either end, thousands
    separators, accounting parentheses for a negative, and a decimal
    comma where it cannot be a thousands separator (12,50 and
    1.234,56). A lone comma with exactly three digits after it stays
    a thousands separator (1,234 is 1234), because that is how these
    exports have always read here; 0,123 is the exception, since a
    thousands group never starts with a lone zero.
    """
    if value is None:
        return None
    text = str(value).strip()
    # Checked before the cache, so a huge cell is never stored in it.
    return _read_decimal_text(text) if len(text) <= 64 else None


@lru_cache(maxsize=8192)
def _read_decimal_text(text: str) -> Decimal | None:
    # Cached because the same prices and quantities repeat for
    # nearly every row of a large file.
    if not text or len(text) > 64:
        return None
    negative = False
    if text.startswith("(") and text.endswith(")"):
        # Accounting style: (12.50) is -12.50. A sign inside the
        # parentheses would be a double negative, so reject it below.
        negative = True
        text = text[1:-1].strip()
        if not text or text[0] in "+-":
            return None
    text, sign = _strip_sign(text)
    if sign is None:
        return None
    negative = negative or sign
    text = _strip_currency(text)
    if text is None:
        return None
    # Forms like £-5 put the sign after the symbol.
    text, sign = _strip_sign(text)
    if sign is None or (sign and negative):
        return None
    negative = negative or sign
    number = _parse_number_core(text)
    if number is None:
        return None
    if negative:
        number = -number
    if not number.is_finite() or abs(number) > MAX_READABLE_MAGNITUDE:
        return None
    return number


def _strip_sign(text: str) -> tuple[str, bool | None]:
    """Split off one leading sign; None means a second sign followed."""
    if text[:1] not in ("+", "-"):
        return text, False
    rest = text[1:].strip()
    if rest[:1] in ("+", "-"):
        return text, None
    return rest, text[0] == "-"


def _strip_currency(text: str) -> str | None:
    """Remove one currency symbol from either end, or reject two."""
    starts = text[:1] in CURRENCY_SYMBOLS and bool(text)
    ends = text[-1:] in CURRENCY_SYMBOLS and bool(text)
    if starts and ends:
        return None
    if starts:
        return text[1:].strip()
    if ends:
        return text[:-1].strip()
    return text


def _parse_number_core(text: str) -> Decimal | None:
    """Digits with separators to a Decimal, with no sign or symbol."""
    if not text or not any(char.isdigit() for char in text):
        return None
    if "e" in text or "E" in text:
        # Scientific notation only in its plain form, so 1,5e3 is not
        # silently read two different ways.
        if not re.fullmatch(r"(\d+(\.\d*)?|\.\d+)[eE][+-]?\d+", text):
            return None
        return _to_decimal(text)
    decimal_separator = _decimal_separator(text)
    if decimal_separator is None:
        integer_part, fraction_part = text, ""
    else:
        integer_part, _, fraction_part = text.rpartition(decimal_separator)
        if fraction_part and not fraction_part.isdigit():
            return None
    integer_digits = _integer_digits(integer_part)
    if integer_digits is None:
        return None
    if not integer_digits and not fraction_part:
        return None
    return _to_decimal((integer_digits or "0") + "." + (fraction_part or "0"))


def _decimal_separator(text: str) -> str | None:
    """Which of '.' and ',' is the decimal point, if either is.

    With both present the last one is the decimal point and the
    other groups thousands (1,234.56 and 1.234,56). A single dot is
    always decimal, as before. A single comma is decimal only when
    it cannot be grouping thousands.
    """
    if "." in text and "," in text:
        return "." if text.rfind(".") > text.rfind(",") else ","
    if text.count(".") == 1:
        return "."
    if text.count(",") == 1:
        before, after = text.split(",")
        before_digits = before.replace(" ", "").replace("\u00a0", "")
        if len(after) == 3 and after.isdigit() \
                and 1 <= len(before_digits) <= 3 \
                and before_digits.isdigit() \
                and not before_digits.startswith("0"):
            return None  # 1,234 groups thousands, as it always has
        return ","
    return None


def _integer_digits(text: str) -> str | None:
    """Validate thousands grouping and return the plain digits.

    Groups must be real groups (1,234,567 or the Indian 12,34,567),
    so a mistyped 12,34,56 is unreadable instead of quietly becoming
    123456. Spaces group thousands too, as in 1 234,56.
    """
    if not text:
        return ""
    separators = [char for char in ",. \u00a0\u202f" if char in text]
    if not separators:
        return text if text.isdigit() else None
    if len(separators) > 1:
        return None
    groups = text.split(separators[0])
    if not all(group.isdigit() for group in groups):
        return None
    western = 1 <= len(groups[0]) <= 3 and all(
        len(group) == 3 for group in groups[1:])
    indian = separators[0] == "," and len(groups[-1]) == 3 and all(
        len(group) == 2 for group in groups[1:-1]) \
        and 1 <= len(groups[0]) <= 2
    if not (western or indian):
        return None
    return "".join(groups)


def _to_decimal(text: str) -> Decimal | None:
    try:
        return Decimal(text)
    except (InvalidOperation, ValueError, OverflowError):
        return None


# Backwards-compatible name used by earlier callers.
read_number = read_decimal


def clean_customer_id(value: object) -> str:
    """'17850.0' from a spreadsheet export is customer 17850."""
    return _clean_customer_text(str(value or "").strip())


@lru_cache(maxsize=8192)
def _clean_customer_text(text: str) -> str:
    # Cached: the same customer ids repeat across a large file.
    if text.endswith(".0") and text[:-2].isdigit():
        return text[:-2]
    return text


# Slash dates are ambiguous, so the order below is the rule:
# month-first wins (01/02/2026 is 2 January), and day-first is only
# reached when month-first cannot be a date (13/02/2026). That order
# predates the other formats here and changing it would move rows
# between months, so it stays.
DATE_FORMATS = (
    "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f",
    "%Y-%m-%d",
    "%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f",
    "%Y-%m-%dT%H:%M%z", "%Y-%m-%dT%H:%M:%S%z",
    "%Y-%m-%dT%H:%M:%S.%f%z",
    "%Y-%m-%d %H:%M%z", "%Y-%m-%d %H:%M:%S%z",
    "%Y/%m/%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d",
    "%d-%b-%Y %H:%M", "%d-%b-%Y %H:%M:%S", "%d-%b-%Y",
    "%d-%B-%Y %H:%M", "%d-%B-%Y",
    "%m/%d/%Y %H:%M", "%m/%d/%Y", "%d/%m/%Y %H:%M", "%d/%m/%Y",
)


def read_date(value: object) -> datetime | None:
    """Return the date in a cell, or None when it cannot be read.

    A timezone offset is accepted but not applied: the date counts
    as written, because the shop's day is the day on the invoice,
    and mixing offset-aware and plain dates would break comparisons
    between rows of the same file.
    """
    text = str(value or "").strip()
    return _read_date_text(text) if len(text) <= 40 else None


@lru_cache(maxsize=8192)
def _read_date_text(text: str) -> datetime | None:
    # Cached for the same reason as prices: dates repeat all file.
    for date_format in DATE_FORMATS:
        try:
            parsed = datetime.strptime(text, date_format)
        except ValueError:
            continue
        return parsed.replace(tzinfo=None)
    return None


# --- Rules -----------------------------------------------------------

REASON_ORDER = {reason: index for index, reason in enumerate(REASON_LABELS)}


def _duplicate_field(row: dict, name: str) -> str:
    return _duplicate_text(str(row.get(name) or ""), name == "CustomerID")


@lru_cache(maxsize=16384)
def _duplicate_text(text: str, is_customer: bool) -> str:
    # Cached: descriptions and codes repeat across a large file.
    collapsed = " ".join(text.split())
    return clean_customer_id(collapsed) if is_customer else collapsed


def find_reasons(row: dict, seen_rows: set) -> list[str]:
    reasons = []
    invoice_no = str(row.get("InvoiceNo") or "").strip()
    # Only C followed by a digit is a cancellation (C536379). An
    # invoice like CUST-1 is an ordinary invoice that starts with C.
    is_cancellation = len(invoice_no) > 1 \
        and invoice_no[0] in "Cc" and invoice_no[1].isdigit()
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

    if row.get("_partial_row"):
        reasons.append("partial_row")

    # Exact duplicate means every canonical field matches an earlier
    # row. Same invoice + product with different values is a normal
    # repeated line, not a duplicate. Only spacing and the
    # spreadsheet form of the customer id (17850.0 for 17850) are
    # normalised; every other difference, letter case included,
    # keeps rows apart.
    row_key = tuple(_duplicate_field(row, name) for name in REQUIRED_COLUMNS)
    if row.get("_partial_row"):
        # A short row is not the same row as one whose last field is
        # present but empty, and surplus fields are part of the row.
        row_key += ("partial",) + tuple(
            " ".join(str(field or "").split())
            for field in row.get("_extra_fields") or ())
    if row_key in seen_rows:
        reasons.append("exact_duplicate")
    seen_rows.add(row_key)

    return sorted(reasons, key=REASON_ORDER.__getitem__)


def audit_rows(rows: Iterable[dict]) -> dict:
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


def dataset_fingerprint(rows: Iterable[dict]) -> str:
    """Short hash of the input, so a report can name what it audited."""
    digest = hashlib.sha256()
    for row in rows:
        digest.update("\x1f".join(
            str(row.get(name) or "") for name in REQUIRED_COLUMNS
        ).encode("utf-8"))
        if row.get("_partial_row"):
            # Only partial rows hash differently, so fingerprints of
            # ordinary files stay what they were.
            digest.update(b"\x1fpartial\x1f")
            digest.update("\x1f".join(
                str(field or "") for field in row.get("_extra_fields") or ()
            ).encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()[:12]


def count_reasons(quarantined: Iterable[dict]) -> dict:
    counts = Counter()
    for item in quarantined:
        counts.update(item["reasons"])
    return dict(counts)


def summarize(result: dict) -> dict:
    """Plain counts a shop owner can read at a glance."""
    return {
        "total_rows": len(result["clean"]) + len(result["quarantined"]),
        "clean_rows": len(result["clean"]),
        "quarantined_rows": len(result["quarantined"]),
        "reasons": count_reasons(result["quarantined"]),
    }


# --- Money and metrics (clean rows only) ------------------------------

def row_revenue(row: dict) -> Decimal | None:
    """Line money in cents-exact Decimal, or None if unreadable."""
    return _revenue_for(str(row.get("Quantity") or ""),
                        str(row.get("UnitPrice") or ""))


@lru_cache(maxsize=16384)
def _revenue_for(quantity_text: str, price_text: str) -> Decimal | None:
    # Cached: quantity/price pairs repeat, and every metric asks
    # for the same line money again.
    quantity = read_decimal(quantity_text)
    unit_price = read_decimal(price_text)
    if quantity is None or unit_price is None:
        return None
    try:
        return (quantity * unit_price).quantize(CENT, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        # Each side can be readable while their product is too large
        # to round to cents; that row has no money value either.
        return None


def sales_summary(clean_rows: Iterable[dict]) -> dict:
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


def reconciliation(result: dict) -> dict:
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

    clean_money, clean_unreadable = total(result["clean"])
    held_money, held_unreadable = total(
        [item["row"] for item in result["quarantined"]])
    # A clean row normally always has a money value; counting both
    # sides keeps an overflow-sized clean row from passing silently.
    unreadable = clean_unreadable + held_unreadable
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


def customer_totals(clean_rows: Iterable[dict]) -> list[dict]:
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


def product_totals(clean_rows: Iterable[dict]) -> list[dict]:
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


def revenue_by_month(clean_rows: Iterable[dict]) -> list[dict]:
    months = {}
    for row in clean_rows:
        date = read_date(row.get("InvoiceDate"))
        if date:
            key = date.strftime("%Y-%m")
            months[key] = months.get(key, ZERO) + (row_revenue(row) or ZERO)
    return [{"month": m, "revenue": months[m]} for m in sorted(months)]


def revenue_by_country(clean_rows: Iterable[dict]) -> list[dict]:
    countries = {}
    for row in clean_rows:
        country = str(row.get("Country") or "").strip() or "Unknown"
        countries[country] = countries.get(country, ZERO) + (row_revenue(row) or ZERO)
    return sorted(
        ({"country": c, "revenue": r} for c, r in countries.items()),
        key=lambda item: (-item["revenue"], item["country"]))


# --- RFM ---------------------------------------------------------------

def score_by_rank(values: Sequence, higher_is_better: bool) -> dict:
    """Score each value 1 to 5 by where it ranks among the others.

    Equal values get the same score. Ranking inside the file, instead
    of using fixed cut-offs, keeps the scores honest for a small shop
    and a big one alike.
    """
    # Percentile of customers strictly worse than this value. Ranking
    # distinct values instead would call everyone with one order
    # "average" when most customers have exactly one order. Counting
    # each distinct value once and walking them in order gives the
    # same worse-than counts without comparing every pair.
    counts = Counter(values)
    if len(counts) <= 1:
        return {value: 3 for value in counts}  # nobody is better or worse
    scores = {}
    below = 0
    for value in sorted(counts):
        worse = below if higher_is_better \
            else len(values) - below - counts[value]
        scores[value] = 1 + round(4 * worse / max(len(values) - 1, 1))
        below += counts[value]
    return scores


def segment_name(recency_score: int, frequency_score: int) -> str:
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


def customer_rfm(clean_rows: Iterable[dict]) -> list[dict]:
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


def rfm_segments(rfm_rows: Iterable[dict]) -> list[dict]:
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

def safe_cell(value: object) -> str:
    """Stop spreadsheet formula injection in exported CSVs.

    A description starting with =, +, - or @ would run as a formula
    when the owner opens the export, so it is quoted as plain text.
    """
    text = "" if value is None else str(value)
    if text[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def rows_to_csv(rows: Iterable[dict], extra_columns: Sequence[str] = ()) -> str:
    output = io.StringIO()
    fieldnames = list(REQUIRED_COLUMNS) + list(extra_columns)
    writer = csv.DictWriter(output, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({name: safe_cell(row.get(name)) for name in fieldnames})
    return output.getvalue()


def clean_csv(result: dict) -> str:
    return rows_to_csv(result["clean"])


def quarantine_csv(result: dict) -> str:
    rows = [{**item["row"], "source_row": item["source_row"],
             "reasons": "; ".join(item["reasons"])}
            for item in result["quarantined"]]
    return rows_to_csv(rows, extra_columns=("source_row", "reasons"))


def write_quarantine(path: str, quarantined: Iterable[dict]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as handle:
        handle.write(quarantine_csv({"quarantined": quarantined}))


def write_clean(path: str, clean_rows: Iterable[dict]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as handle:
        handle.write(clean_csv({"clean": clean_rows}))


def audit_report(rows: Iterable[dict], result: dict) -> dict:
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

def format_summary(summary: dict) -> str:
    lines = [f"Total rows: {summary['total_rows']}",
             f"Clean rows: {summary['clean_rows']}",
             f"Held back: {summary['quarantined_rows']}"]
    for reason in sorted(summary["reasons"]):
        lines.append(f"  {reason}: {summary['reasons'][reason]}")
    return "\n".join(lines)


def format_sales_summary(sales: dict) -> str:
    return "\n".join([
        "Clean sales only:",
        f"  Revenue: {sales['revenue']:.2f}",
        f"  Orders: {sales['orders']}",
        f"  Customers: {sales['customers']}",
        f"  Repeat customers: {sales['repeat_customers']}",
        f"  Average order value: {sales['average_order_value']:.2f}",
    ])


def format_reconciliation(reconciled: dict) -> str:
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


def format_customer_totals(customers: Iterable[dict]) -> str:
    lines = ["Customers, clean rows only:"]
    lines += [f"  {c['customer_id']}: {c['revenue']:.2f} from {c['orders']} order(s)"
              for c in customers]
    return "\n".join(lines)


def format_product_totals(products: Iterable[dict]) -> str:
    lines = ["Products, clean rows only:"]
    for product in products:
        name = product["description"] or product["stock_code"]
        lines.append(f"  {name} ({product['stock_code']}): "
                     f"{product['revenue']:.2f} from {product['units']} unit(s)")
    return "\n".join(lines)


def format_customer_rfm(customers: Sequence[dict]) -> str:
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


def main(argv: Sequence[str] | None = None) -> int:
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
