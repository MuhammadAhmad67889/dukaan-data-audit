"""A small web page for the Dukaan audit.

Paste a sales CSV (or pick the file, the page reads it into the box),
and the same audit the command line runs shows up as cards: clean vs
held back, the money reconciliation, and clean-only customer and
product totals. Held-back rows are listed with their reasons.

Local demo only: `python3 web.py`, then open http://127.0.0.1:8000
"""

import csv
import html
import io
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs

from audit import (
    audit_rows,
    customer_totals,
    product_totals,
    reconciliation,
    sales_summary,
    summarize,
)


def parse_csv_text(text):
    return list(csv.DictReader(io.StringIO(text)))


def money(value):
    return f"{value:.2f}"


def card(title, value, note=""):
    note_html = f'<p class="text-sm text-stone-500">{html.escape(note)}</p>' if note else ""
    return (
        '<div class="rounded-xl bg-white p-4 shadow-sm ring-1 ring-stone-200">'
        f'<p class="text-sm text-stone-500">{html.escape(title)}</p>'
        f'<p class="mt-1 text-2xl font-semibold text-stone-900">{html.escape(str(value))}</p>'
        f"{note_html}</div>"
    )


def totals_list(title, lines):
    items = "".join(
        f'<li class="flex justify-between gap-4 py-1 text-sm">'
        f"<span>{html.escape(name)}</span>"
        f'<span class="font-medium">{html.escape(detail)}</span></li>'
        for name, detail in lines
    )
    if not items:
        items = '<li class="py-1 text-sm text-stone-500">Nothing clean to show yet.</li>'
    return (
        '<section class="rounded-xl bg-white p-4 shadow-sm ring-1 ring-stone-200">'
        f'<h2 class="font-semibold text-stone-900">{html.escape(title)}</h2>'
        f'<ul class="mt-2 divide-y divide-stone-100">{items}</ul></section>'
    )


def held_back_table(quarantined):
    if not quarantined:
        return ""
    rows = ""
    for item in quarantined:
        row = item["row"]
        cells = "".join(
            f'<td class="px-2 py-1">{html.escape(str(row.get(name) or ""))}</td>'
            for name in ("InvoiceNo", "Description", "Quantity", "UnitPrice", "CustomerID")
        )
        reasons = ", ".join(item["reasons"])
        rows += (
            f'<tr class="border-t border-stone-100 text-sm">{cells}'
            f'<td class="px-2 py-1 text-red-700">{html.escape(reasons)}</td></tr>'
        )
    return (
        '<section class="overflow-x-auto rounded-xl bg-white p-4 shadow-sm '
        'ring-1 ring-stone-200">'
        '<h2 class="font-semibold text-stone-900">Held-back rows, with reasons</h2>'
        '<table class="mt-2 w-full text-left"><thead><tr class="text-sm text-stone-500">'
        "<th class=\"px-2 py-1\">Invoice</th><th class=\"px-2 py-1\">Product</th>"
        "<th class=\"px-2 py-1\">Qty</th><th class=\"px-2 py-1\">Price</th>"
        "<th class=\"px-2 py-1\">Customer</th><th class=\"px-2 py-1\">Why held back</th>"
        f"</tr></thead><tbody>{rows}</tbody></table></section>"
    )


def render_report(rows):
    result = audit_rows(rows)
    summary = summarize(result)
    sales = sales_summary(result["clean"])
    reconciled = reconciliation(result)

    reason_note = ", ".join(
        f"{reason} {count}" for reason, count in sorted(summary["reasons"].items())
    )
    cards = "".join(
        [
            card("Rows checked", summary["total_rows"]),
            card("Clean rows", summary["clean_rows"]),
            card("Held back", summary["quarantined_rows"], reason_note),
            card("Clean revenue", money(sales["revenue"]),
                 f"raw {money(reconciled['raw_revenue'])}, "
                 f"held back {money(reconciled['held_back_revenue'])}"),
            card("Orders (clean)", sales["orders"],
                 f"average {money(sales['average_order_value'])}"),
            card("Customers (clean)", sales["customers"],
                 f"{sales['repeat_customers']} repeat"),
        ]
    )
    customers = totals_list(
        "Customers, clean rows only",
        [
            (customer["customer_id"],
             f"{money(customer['revenue'])} · {customer['orders']} order(s)")
            for customer in customer_totals(result["clean"])
        ],
    )
    products = totals_list(
        "Products, clean rows only",
        [
            (product["description"] or product["stock_code"],
             f"{money(product['revenue'])} · {product['units']} unit(s)")
            for product in product_totals(result["clean"])
        ],
    )
    return (
        f'<div class="grid grid-cols-2 gap-3 md:grid-cols-3">{cards}</div>'
        f'<div class="mt-4 grid gap-4 md:grid-cols-2">{customers}{products}</div>'
        f'<div class="mt-4">{held_back_table(result["quarantined"])}</div>'
    )


def render_page(report_html="", csv_text=""):
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Dukaan Data Audit</title>
<script src="https://cdn.tailwindcss.com"></script>
</head>
<body class="bg-stone-100 text-stone-900">
<main class="mx-auto max-w-4xl p-4 md:p-8">
<h1 class="text-2xl font-bold">Dukaan Data Audit</h1>
<p class="mt-1 text-stone-600">Paste a sales CSV and see which rows are
held back, and why. Nothing is deleted silently. Demo data is the UCI
Online Retail set, labelled as demo data.</p>
<form method="post" class="mt-4 rounded-xl bg-white p-4 shadow-sm ring-1 ring-stone-200">
<label class="text-sm font-medium" for="csv_file">Pick a CSV file, or paste below</label>
<input id="csv_file" type="file" accept=".csv,text/csv" class="mt-1 block text-sm">
<textarea id="csv_text" name="csv_text" rows="8"
class="mt-3 w-full rounded-lg border border-stone-300 p-2 font-mono text-xs"
placeholder="InvoiceNo,StockCode,Description,Quantity,InvoiceDate,UnitPrice,CustomerID,Country">{html.escape(csv_text)}</textarea>
<button class="mt-3 rounded-lg bg-stone-900 px-4 py-2 text-sm font-medium text-white">
Run the audit</button>
</form>
<div class="mt-4">{report_html}</div>
</main>
<script>
// Reading the file in the browser keeps the server simple: the audit
// only ever receives CSV text, whichever way it was supplied.
document.getElementById('csv_file').addEventListener('change', async (event) => {{
  const file = event.target.files[0];
  if (file) document.getElementById('csv_text').value = await file.text();
}});
</script>
</body>
</html>"""


class AuditHandler(BaseHTTPRequestHandler):
    def send_page(self, page):
        body = page.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.send_page(render_page())

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        fields = parse_qs(self.rfile.read(length).decode("utf-8"))
        csv_text = fields.get("csv_text", [""])[0]
        report = render_report(parse_csv_text(csv_text)) if csv_text.strip() else ""
        self.send_page(render_page(report, csv_text))

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    print("Dukaan Data Audit at http://127.0.0.1:8000")
    HTTPServer(("127.0.0.1", 8000), AuditHandler).serve_forever()
