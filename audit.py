"""First slice of Dukaan Data Audit: flag bad rows, never delete them.

Each row keeps every reason it was flagged, so the shop owner can see
why a row was held back instead of wondering where it went.
"""

import csv


def read_rows(path):
    with open(path, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def read_number(value):
    """Return the number in a cell, or None when it cannot be read.

    Messy cells are what this audit exists to flag, so a blank or
    unreadable value must become a reason, never a crash.
    """
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def find_reasons(row, seen_rows):
    reasons = []

    invoice_no = str(row.get("InvoiceNo") or "").strip()
    is_cancellation = invoice_no.startswith("C")
    if is_cancellation:
        reasons.append("cancellation")

    quantity = read_number(row.get("Quantity"))
    if quantity is None:
        reasons.append("unreadable_quantity")
    # A cancellation is expected to have a negative quantity, so only
    # flag negative quantities on ordinary invoices.
    elif not is_cancellation and quantity < 0:
        reasons.append("negative_quantity")

    if not str(row.get("CustomerID") or "").strip():
        reasons.append("missing_customer")

    unit_price = read_number(row.get("UnitPrice"))
    if unit_price is None:
        reasons.append("unreadable_price")
    elif unit_price <= 0:
        reasons.append("zero_or_negative_price")

    row_key = tuple(row.values())
    if row_key in seen_rows:
        reasons.append("exact_duplicate")
    seen_rows.add(row_key)

    return reasons


def audit_rows(rows):
    seen_rows = set()
    clean = []
    quarantined = []

    for row in rows:
        reasons = find_reasons(row, seen_rows)
        if reasons:
            quarantined.append({"row": row, "reasons": reasons})
        else:
            clean.append(row)

    return {"clean": clean, "quarantined": quarantined}


def count_reasons(quarantined):
    counts = {}
    for item in quarantined:
        for reason in item["reasons"]:
            counts[reason] = counts.get(reason, 0) + 1
    return counts


def summarize(result):
    """Plain counts a shop owner can read at a glance."""
    return {
        "total_rows": len(result["clean"]) + len(result["quarantined"]),
        "clean_rows": len(result["clean"]),
        "quarantined_rows": len(result["quarantined"]),
        "reasons": count_reasons(result["quarantined"]),
    }


def sales_summary(clean_rows):
    """Revenue and repeat-customer numbers from the clean rows only.

    Held-back rows never reach these totals, so a cancellation, a
    duplicate, or a missing customer cannot quietly inflate sales.
    """
    revenue = 0.0
    orders = set()
    orders_by_customer = {}

    for row in clean_rows:
        quantity = read_number(row.get("Quantity")) or 0
        unit_price = read_number(row.get("UnitPrice")) or 0
        revenue += quantity * unit_price

        invoice_no = str(row.get("InvoiceNo") or "").strip()
        customer_id = str(row.get("CustomerID") or "").strip()
        if invoice_no:
            orders.add(invoice_no)
            if customer_id:
                orders_by_customer.setdefault(customer_id, set()).add(invoice_no)

    repeat_customers = sum(
        1 for customer_orders in orders_by_customer.values() if len(customer_orders) > 1
    )
    return {
        "revenue": round(revenue, 2),
        "orders": len(orders),
        "customers": len(orders_by_customer),
        "repeat_customers": repeat_customers,
        "average_order_value": round(revenue / len(orders), 2) if orders else 0,
    }


def row_revenue(row):
    """Money on one row, or None when quantity or price cannot be read."""
    quantity = read_number(row.get("Quantity"))
    unit_price = read_number(row.get("UnitPrice"))
    if quantity is None or unit_price is None:
        return None
    return quantity * unit_price


def reconciliation(result):
    """Raw revenue beside clean revenue, so the gap is explained.

    Raw counts every row whose quantity and price can be read, including
    cancellations, duplicates and missing-customer rows. Clean counts
    only the rows that passed. The difference is the held-back money,
    and raw minus held back must land back on clean.
    """
    raw_revenue = 0.0
    unreadable_rows = 0
    for row in result["clean"] + [item["row"] for item in result["quarantined"]]:
        revenue = row_revenue(row)
        if revenue is None:
            unreadable_rows += 1
        else:
            raw_revenue += revenue

    clean_revenue = sales_summary(result["clean"])["revenue"]
    return {
        "raw_revenue": round(raw_revenue, 2),
        "clean_revenue": clean_revenue,
        "held_back_revenue": round(raw_revenue - clean_revenue, 2),
        "unreadable_rows": unreadable_rows,
    }


def customer_totals(clean_rows):
    """Clean revenue and order count per customer, biggest first."""
    totals = {}
    for row in clean_rows:
        customer_id = str(row.get("CustomerID") or "").strip()
        if not customer_id:
            continue
        entry = totals.setdefault(
            customer_id, {"customer_id": customer_id, "revenue": 0.0, "orders": set()}
        )
        entry["revenue"] += row_revenue(row) or 0
        invoice_no = str(row.get("InvoiceNo") or "").strip()
        if invoice_no:
            entry["orders"].add(invoice_no)

    customers = [
        {
            "customer_id": entry["customer_id"],
            "revenue": round(entry["revenue"], 2),
            "orders": len(entry["orders"]),
        }
        for entry in totals.values()
    ]
    return sorted(customers, key=lambda customer: -customer["revenue"])


def product_totals(clean_rows):
    """Clean revenue and units per product, biggest first.

    Grouped by stock code, keeping the first description seen for it.
    Held-back rows never reach this list, so a duplicate or a
    cancellation cannot make a product look like a best seller.
    """
    totals = {}
    for row in clean_rows:
        stock_code = str(row.get("StockCode") or "").strip()
        if not stock_code:
            continue
        entry = totals.setdefault(
            stock_code,
            {
                "stock_code": stock_code,
                "description": str(row.get("Description") or "").strip(),
                "revenue": 0.0,
                "units": 0.0,
            },
        )
        entry["revenue"] += row_revenue(row) or 0
        entry["units"] += read_number(row.get("Quantity")) or 0

    products = [
        {
            "stock_code": entry["stock_code"],
            "description": entry["description"],
            "revenue": round(entry["revenue"], 2),
            "units": int(entry["units"])
            if entry["units"] == int(entry["units"])
            else entry["units"],
        }
        for entry in totals.values()
    ]
    return sorted(products, key=lambda product: -product["revenue"])


def write_quarantine(path, quarantined):
    """Write held-back rows to a CSV the shop owner can open and fix.

    Every original column is kept and the reasons ride along in one extra
    column, so a flagged row can be corrected and re-imported instead of
    being lost.
    """
    fieldnames = []
    for item in quarantined:
        for name in item["row"]:
            if name not in fieldnames:
                fieldnames.append(name)

    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames + ["reasons"])
        writer.writeheader()
        for item in quarantined:
            row = dict(item["row"])
            row["reasons"] = "; ".join(item["reasons"])
            writer.writerow(row)


def format_summary(summary):
    lines = [
        f"Total rows: {summary['total_rows']}",
        f"Clean rows: {summary['clean_rows']}",
        f"Held back: {summary['quarantined_rows']}",
    ]
    for reason in sorted(summary["reasons"]):
        lines.append(f"  {reason}: {summary['reasons'][reason]}")
    return "\n".join(lines)


def format_sales_summary(sales):
    return "\n".join(
        [
            "Clean sales only:",
            f"  Revenue: {sales['revenue']:.2f}",
            f"  Orders: {sales['orders']}",
            f"  Customers: {sales['customers']}",
            f"  Repeat customers: {sales['repeat_customers']}",
            f"  Average order value: {sales['average_order_value']:.2f}",
        ]
    )


def format_reconciliation(reconciled):
    lines = [
        "Reconciliation:",
        f"  Raw revenue: {reconciled['raw_revenue']:.2f}",
        f"  Held back: {reconciled['held_back_revenue']:.2f}",
        f"  Clean revenue: {reconciled['clean_revenue']:.2f}",
    ]
    if reconciled["unreadable_rows"]:
        lines.append(
            f"  Rows with unreadable quantity or price: {reconciled['unreadable_rows']}"
        )
    return "\n".join(lines)


def format_customer_totals(customers):
    lines = ["Customers, clean rows only:"]
    for customer in customers:
        lines.append(
            f"  {customer['customer_id']}: {customer['revenue']:.2f} "
            f"from {customer['orders']} order(s)"
        )
    return "\n".join(lines)


def format_product_totals(products):
    lines = ["Products, clean rows only:"]
    for product in products:
        name = product["description"] or product["stock_code"]
        lines.append(
            f"  {name} ({product['stock_code']}): {product['revenue']:.2f} "
            f"from {product['units']} unit(s)"
        )
    return "\n".join(lines)


def main(argv):
    if len(argv) < 2:
        print("Usage: python3 audit.py <sales.csv> [quarantine.csv]")
        return 2

    result = audit_rows(read_rows(argv[1]))
    print(format_summary(summarize(result)))
    print(format_reconciliation(reconciliation(result)))
    print(format_sales_summary(sales_summary(result["clean"])))
    print(format_customer_totals(customer_totals(result["clean"])))
    print(format_product_totals(product_totals(result["clean"])))

    if len(argv) > 2:
        write_quarantine(argv[2], result["quarantined"])
        print(f"Held-back rows written to {argv[2]}")

    return 0


if __name__ == "__main__":
    import sys

    sys.exit(main(sys.argv))
