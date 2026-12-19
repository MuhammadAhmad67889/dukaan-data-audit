"""Web page for the Dukaan audit, same engine as the command line.

Upload or paste a sales CSV and see clean vs held back, the money
reconciliation, clean-only customer/product/RFM numbers, and the
held-back rows with plain reasons. Downloads re-run the same audit.

Data is processed in memory and never stored. Local run:
`python3 web.py`, then open http://127.0.0.1:8000
On a host, set PORT and it binds 0.0.0.0.
"""

import html
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

from audit import (
    REASON_LABELS,
    AuditInputError,
    audit_report,
    audit_rows,
    clean_csv,
    customer_rfm,
    dataset_fingerprint,
    parse_csv_text,
    product_totals,
    quarantine_csv,
    reconciliation,
    revenue_by_month,
    rfm_segments,
    sales_summary,
    summarize,
)

MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # a sales export, not a data lake
MAX_TABLE_ROWS = 200  # render cap; downloads always carry every row


def money(value):
    return f"{value:,.2f}"


def esc(value):
    return html.escape(str(value))


def card(title, value, note=""):
    note_html = f'<p class="mt-1 text-sm text-stone-500">{esc(note)}</p>' if note else ""
    return (
        '<div class="rounded-lg bg-white p-4 ring-1 ring-stone-200">'
        f'<p class="text-sm text-stone-500">{esc(title)}</p>'
        f'<p class="mt-1 text-2xl font-semibold tabular-nums">{esc(value)}</p>'
        f"{note_html}</div>"
    )


def section(title, body, note=""):
    note_html = f'<p class="mt-1 text-sm text-stone-500">{esc(note)}</p>' if note else ""
    return (
        '<section class="rounded-lg bg-white p-4 ring-1 ring-stone-200">'
        f'<h2 class="font-semibold">{esc(title)}</h2>{note_html}{body}</section>'
    )


def totals_list(title, lines, note=""):
    items = "".join(
        '<li class="flex justify-between gap-4 py-1.5 text-sm">'
        f"<span>{esc(name)}</span>"
        f'<span class="font-medium tabular-nums">{esc(detail)}</span></li>'
        for name, detail in lines
    ) or '<li class="py-1.5 text-sm text-stone-500">Nothing clean to show yet.</li>'
    return section(title, f'<ul class="mt-2 divide-y divide-stone-100">{items}</ul>', note)


def reconciliation_panel(reconciled):
    balanced = reconciled["status"] == "balanced"
    status = ("Balanced: every readable pound is accounted for."
              if balanced else
              f"Incomplete: {reconciled['unreadable_rows']} row(s) have no "
              "readable quantity or price, so their money cannot be counted.")
    colour = "text-teal-800" if balanced else "text-amber-800"
    parts = [
        ("Raw revenue", reconciled["raw_revenue"]),
        ("Clean revenue", reconciled["clean_revenue"]),
        ("Held back", reconciled["held_back_revenue"]),
    ]
    cells = "".join(
        '<div class="flex-1 px-2 py-1 text-center">'
        f'<p class="text-sm text-stone-500">{esc(name)}</p>'
        f'<p class="text-xl font-semibold tabular-nums">{money(value)}</p></div>'
        + ('<div class="self-center text-stone-400" aria-hidden="true">'
           + ("=" if index == 0 else "+") + "</div>" if index < 2 else "")
        for index, (name, value) in enumerate(parts)
    )
    body = (
        f'<div class="mt-3 flex flex-wrap items-stretch">{cells}</div>'
        f'<p class="mt-2 text-sm font-medium {colour}">{esc(status)} '
        f'Difference {money(reconciled["difference"])}.</p>'
    )
    return section("Can I trust these numbers?", body,
                   "Raw = clean + held back, each side summed on its own.")


def reason_breakdown(summary):
    if not summary["reasons"]:
        return section("Why rows were held back",
                       '<p class="mt-2 text-sm">Nothing was held back.</p>')
    lines = [
        (REASON_LABELS.get(reason, reason), f"{count} row(s)")
        for reason, count in sorted(summary["reasons"].items(),
                                    key=lambda item: -item[1])
    ]
    return totals_list(
        "Why rows were held back", lines,
        "One row can have several reasons, so these counts overlap and "
        "do not add up to the held-back total.")


def month_bars(months):
    if not months:
        return ""
    biggest = max(month["revenue"] for month in months) or 1
    rows = "".join(
        '<li class="flex items-center gap-3 py-1 text-sm">'
        f'<span class="w-16 tabular-nums">{esc(m["month"])}</span>'
        '<span class="h-3 flex-1 rounded bg-stone-100">'
        f'<span class="block h-3 rounded bg-teal-700" '
        f'style="width:{max(1, round(100 * float(m["revenue"] / biggest)))}%"></span></span>'
        f'<span class="w-24 text-right tabular-nums">{money(m["revenue"])}</span></li>'
        for m in months
    )
    return section("Clean revenue by month",
                   f'<ul class="mt-2">{rows}</ul>',
                   "Clean rows only. The table values are the exact numbers.")


def held_back_table(quarantined, reason_filter=""):
    shown = [item for item in quarantined
             if not reason_filter or reason_filter in item["reasons"]]
    if not quarantined:
        return section("Held-back rows",
                       '<p class="mt-2 text-sm">No rows were held back.</p>')
    options = '<option value="">All reasons</option>' + "".join(
        f'<option value="{esc(code)}"'
        f'{" selected" if code == reason_filter else ""}>'
        f'{esc(REASON_LABELS.get(code, code))}</option>'
        for code in sorted({r for item in quarantined for r in item["reasons"]})
    )
    rows = ""
    for item in shown[:MAX_TABLE_ROWS]:
        row = item["row"]
        cells = "".join(
            f'<td class="px-2 py-1.5 tabular-nums">{esc(row.get(name) or "")}</td>'
            for name in ("InvoiceNo", "Description", "Quantity",
                         "UnitPrice", "CustomerID")
        )
        reasons = "; ".join(REASON_LABELS.get(r, r) for r in item["reasons"])
        rows += (f'<tr class="border-t border-stone-100 text-sm">'
                 f'<td class="px-2 py-1.5 text-stone-500">{item["source_row"]}</td>'
                 f"{cells}"
                 f'<td class="px-2 py-1.5 text-red-800">{esc(reasons)}</td></tr>')
    capped = (f'<p class="mt-2 text-sm text-stone-500">Showing first '
              f'{MAX_TABLE_ROWS} of {len(shown)}; the download has every row.</p>'
              if len(shown) > MAX_TABLE_ROWS else "")
    body = (
        '<form method="post" class="mt-3 flex flex-wrap items-center gap-2">'
        '<label class="text-sm" for="reason_filter">Filter</label>'
        f'<select id="reason_filter" name="reason_filter" '
        f'class="rounded-md border border-stone-300 px-2 py-1 text-sm">{options}</select>'
        '<button class="rounded-md bg-stone-800 px-3 py-1 text-sm text-white">'
        "Apply</button></form>"
        '<div class="mt-2 overflow-x-auto"><table class="w-full text-left">'
        '<thead><tr class="text-sm text-stone-500">'
        '<th class="px-2 py-1.5">Row</th><th class="px-2 py-1.5">Invoice</th>'
        '<th class="px-2 py-1.5">Product</th><th class="px-2 py-1.5">Qty</th>'
        '<th class="px-2 py-1.5">Price</th><th class="px-2 py-1.5">Customer</th>'
        '<th class="px-2 py-1.5">Why held back</th></tr></thead>'
        f"<tbody>{rows}</tbody></table></div>{capped}"
    )
    return section(f"Held-back rows ({len(shown)} shown)", body,
                   "Original values, kept so they can be fixed and re-imported.")


def download_buttons():
    buttons = "".join(
        f'<button formaction="/download/{kind}" '
        'class="rounded-md bg-white px-3 py-1.5 text-sm ring-1 ring-stone-300 '
        f'hover:bg-stone-50">{label}</button>'
        for kind, label in (("clean", "Download clean CSV"),
                            ("quarantine", "Download held-back CSV"),
                            ("report", "Download audit report (JSON)"))
    )
    return f'<div class="flex flex-wrap gap-2">{buttons}</div>'


def render_report(rows, reason_filter=""):
    result = audit_rows(rows)
    summary = summarize(result)
    sales = sales_summary(result["clean"])
    reconciled = reconciliation(result)
    rfm = customer_rfm(result["clean"])
    segments = rfm_segments(rfm)
    reference = rfm[0]["reference_date"] if rfm else None

    cards = "".join([
        card("Rows checked", f"{summary['total_rows']:,}"),
        card("Clean rows", f"{summary['clean_rows']:,}"),
        card("Held back", f"{summary['quarantined_rows']:,}",
             "kept with reasons, never deleted"),
        card("Clean revenue", money(sales["revenue"]),
             f"{sales['units']:,} units"),
        card("Orders (clean)", f"{sales['orders']:,}",
             f"average {money(sales['average_order_value'])}"),
        card("Customers (clean)", f"{sales['customers']:,}",
             f"{sales['repeat_customers']:,} repeat "
             f"({sales['repeat_customer_pct']}%)"),
    ])
    customers = totals_list(
        "Customers (RFM), clean rows only",
        [(c["customer_id"] + (f" · {c['segment']}" if c["segment"] else ""),
          f"{money(c['monetary'])} · {c['frequency']} order(s)"
          + (f" · last {c['recency_days']} day(s) ago"
             if c["recency_days"] is not None else " · date unreadable"))
         for c in rfm[:20]],
        (f"Recency measured back from {reference}, the day after the newest "
         "clean order. Segments describe this file's period, not a prediction."
         if reference else ""))
    segment_lines = [(s["segment"], f"{s['customers']:,} customers · {money(s['revenue'])}")
                     for s in segments]
    products = totals_list(
        "Products, clean rows only",
        [(p["description"] or p["stock_code"],
          f"{money(p['revenue'])} · {p['units']:,} unit(s)")
         for p in product_totals(result["clean"])[:20]],
        "Ranked by revenue; units shown so the two are never confused.")
    return (
        f'<p class="text-sm text-stone-500">Dataset fingerprint '
        f'<span class="font-mono">{dataset_fingerprint(rows)}</span> · '
        f"processed in memory, nothing stored.</p>"
        f'<div class="mt-3 grid grid-cols-2 gap-3 md:grid-cols-3">{cards}</div>'
        f'<div class="mt-4">{reconciliation_panel(reconciled)}</div>'
        f'<div class="mt-4 grid gap-4 md:grid-cols-2">'
        f'{reason_breakdown(summary)}{month_bars(revenue_by_month(result["clean"]))}</div>'
        f'<div class="mt-4 grid gap-4 md:grid-cols-2">{customers}'
        f'{totals_list("RFM segments", segment_lines) if segment_lines else products}</div>'
        + (f'<div class="mt-4">{products}</div>' if segment_lines else "")
        + f'<div class="mt-4">{held_back_table(result["quarantined"], reason_filter)}</div>'
        f'<div class="mt-4">{download_buttons()}</div>'
    )


def sample_csv_text():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixture.csv")
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    except OSError:
        return ""


def render_page(report_html="", csv_text="", error=""):
    error_html = (
        f'<div role="alert" class="mt-4 rounded-lg bg-red-50 p-4 text-sm '
        f'text-red-900 ring-1 ring-red-200">{esc(error)}</div>' if error else "")
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Dukaan Data Audit</title>
<style>
/* Utility layer for the classes used below, inlined so the page is
   styled offline and on any host without a CDN or a build step. */
* {{ box-sizing: border-box; }}
body {{ margin:0; font-family: Inter, system-ui, -apple-system, "Segoe UI", sans-serif; }}
h1,h2,p,ul {{ margin:0; }} ul {{ list-style:none; padding:0; }}
button,input,select,textarea {{ font:inherit; cursor:pointer; }}
textarea {{ cursor:text; }}
:focus-visible {{ outline:2px solid #0f766e; outline-offset:2px; }}
@media (prefers-reduced-motion: reduce) {{ * {{ transition:none !important; }} }}
.antialiased{{-webkit-font-smoothing:antialiased}}
.bg-\[\#faf8f4\]{{background:#faf8f4}}.bg-white{{background:#fff}}
.bg-stone-100{{background:#f5f5f4}}.bg-stone-800{{background:#292524}}
.bg-teal-700{{background:#0f766e}}.bg-teal-800{{background:#115e59}}
.hover\:bg-stone-50:hover{{background:#fafaf9}}.hover\:bg-teal-900:hover{{background:#134e4a}}
.block{{display:block}}.flex{{display:flex}}.grid{{display:grid}}
.flex-1{{flex:1}}.flex-wrap{{flex-wrap:wrap}}.items-center{{align-items:center}}
.items-stretch{{align-items:stretch}}.justify-between{{justify-content:space-between}}
.self-center{{align-self:center}}.gap-2{{gap:.5rem}}.gap-3{{gap:.75rem}}.gap-4{{gap:1rem}}
.grid-cols-2{{grid-template-columns:repeat(2,1fr)}}
.max-w-2xl{{max-width:42rem}}.max-w-5xl{{max-width:64rem}}.mx-auto{{margin-inline:auto}}
.w-full{{width:100%}}.w-16{{width:4rem}}.w-24{{width:6rem}}.h-3{{height:.75rem}}
.p-2{{padding:.5rem}}.p-4{{padding:1rem}}.px-2{{padding-inline:.5rem}}
.px-3{{padding-inline:.75rem}}.px-4{{padding-inline:1rem}}
.py-1{{padding-block:.25rem}}.py-1\.5{{padding-block:.375rem}}.py-2{{padding-block:.5rem}}
.mt-1{{margin-top:.25rem}}.mt-2{{margin-top:.5rem}}.mt-3{{margin-top:.75rem}}
.mt-4{{margin-top:1rem}}.mt-5{{margin-top:1.25rem}}.mt-6{{margin-top:1.5rem}}
.border{{border:1px solid}}.border-t{{border-top:1px solid}}
.border-stone-100{{border-color:#f5f5f4}}.border-stone-300{{border-color:#d6d3d1}}
.divide-y>*+*{{border-top:1px solid #f5f5f4}}
.ring-1{{box-shadow:0 0 0 1px var(--ring,#e7e5e4)}}
.ring-stone-200{{--ring:#e7e5e4}}.ring-stone-300{{--ring:#d6d3d1}}
.rounded{{border-radius:.25rem}}.rounded-md{{border-radius:.375rem}}.rounded-lg{{border-radius:.5rem}}
.overflow-x-auto{{overflow-x:auto}}
.font-bold{{font-weight:700}}.font-semibold{{font-weight:600}}.font-medium{{font-weight:500}}
.font-mono{{font-family:ui-monospace,monospace}}.tabular-nums{{font-variant-numeric:tabular-nums}}
.text-xs{{font-size:.75rem}}.text-sm{{font-size:.875rem}}.text-xl{{font-size:1.25rem}}
.text-2xl{{font-size:1.5rem}}.text-3xl{{font-size:1.875rem}}
.text-center{{text-align:center}}.text-left{{text-align:left}}.text-right{{text-align:right}}
.tracking-wide{{letter-spacing:.025em}}
.text-white{{color:#fff}}.text-stone-400{{color:#a8a29e}}.text-stone-500{{color:#78716c}}
.text-stone-600{{color:#57534e}}.text-stone-900{{color:#1c1917}}
.text-teal-800{{color:#115e59}}.text-red-800{{color:#991b1b}}
.sr-only{{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0)}}
@media (min-width:768px){{.md\:grid-cols-2{{grid-template-columns:repeat(2,1fr)}}
.md\:grid-cols-3{{grid-template-columns:repeat(3,1fr)}}.md\:p-8{{padding:2rem}}}}
</style>
</head>
<body class="bg-[#faf8f4] text-stone-900 antialiased">
<main class="mx-auto max-w-5xl p-4 md:p-8">
<header>
<p class="text-sm font-medium tracking-wide text-teal-800">AUDIT FIRST. TRUST YOUR NUMBERS.</p>
<h1 class="mt-1 text-3xl font-bold">Dukaan Data Audit</h1>
<p class="mt-2 max-w-2xl text-stone-600">A shop owner should never trust sales
numbers until every problematic row has been explained. Upload a sales CSV:
clean rows power the numbers, held-back rows stay visible with their reasons.
Nothing is deleted silently, and your file is processed in memory, never stored.</p>
<p class="mt-2 text-sm text-stone-500">Demo data is the UCI Online Retail set
(UK sales, Dec 2010–Dec 2011, CC BY 4.0), labelled as demo data. It is not
Pakistani sales data. Limit {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.</p>
</header>
{error_html}
<form method="post" class="mt-5 rounded-lg bg-white p-4 ring-1 ring-stone-200">
<label class="text-sm font-medium" for="csv_file">Pick a CSV file, or paste below</label>
<input id="csv_file" type="file" accept=".csv,text/csv" class="mt-1 block text-sm">
<label class="sr-only" for="csv_text">Sales CSV text</label>
<textarea id="csv_text" name="csv_text" rows="8" spellcheck="false"
class="mt-3 w-full rounded-md border border-stone-300 p-2 font-mono text-xs"
placeholder="InvoiceNo,StockCode,Description,Quantity,InvoiceDate,UnitPrice,CustomerID,Country">{esc(csv_text)}</textarea>
<div class="mt-3 flex flex-wrap gap-2">
<button class="rounded-md bg-teal-800 px-4 py-2 text-sm font-medium text-white hover:bg-teal-900">
Run the audit</button>
<button type="button" id="sample_button"
class="rounded-md bg-white px-4 py-2 text-sm ring-1 ring-stone-300 hover:bg-stone-50">
Load the demo sample</button>
</div>
<div class="mt-4">{report_html}</div>
</form>
<footer class="mt-6 text-sm text-stone-500">
<p>An order is one invoice. Revenue, customers, products and RFM use clean
rows only. The command line runs the same engine, so both always agree.</p>
</footer>
</main>
<script>
// Reading the file in the browser keeps the server simple: the audit
// only ever receives CSV text, whichever way it was supplied.
const box = document.getElementById('csv_text');
document.getElementById('csv_file').addEventListener('change', async (event) => {{
  const file = event.target.files[0];
  if (file) box.value = await file.text();
}});
document.getElementById('sample_button').addEventListener('click', async () => {{
  box.value = await (await fetch('/sample.csv')).text();
}});
</script>
</body>
</html>"""


class AuditHandler(BaseHTTPRequestHandler):
    server_version = "Dukaan"

    def send_body(self, body, content_type, status=200, filename=None):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if filename:
            self.send_header("Content-Disposition",
                             f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/healthz":
            self.send_body('{"status": "ok"}', "application/json")
        elif self.path == "/sample.csv":
            self.send_body(sample_csv_text(), "text/csv; charset=utf-8")
        elif self.path == "/":
            self.send_body(render_page(), "text/html; charset=utf-8")
        else:
            self.send_body("Not found", "text/plain", status=404)

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > MAX_UPLOAD_BYTES:
            self.send_body(render_page(error=(
                f"That file is over the {MAX_UPLOAD_BYTES // (1024 * 1024)} MB "
                "limit. Split the export or audit a shorter period.")),
                "text/html; charset=utf-8", status=413)
            return
        try:
            fields = parse_qs(self.rfile.read(length).decode("utf-8-sig"))
        except UnicodeDecodeError:
            self.send_body(render_page(error=(
                "That file is not UTF-8 text. Export it as CSV (UTF-8) "
                "and try again.")), "text/html; charset=utf-8", status=400)
            return
        csv_text = fields.get("csv_text", [""])[0]
        try:
            rows = parse_csv_text(csv_text)
        except AuditInputError as error:
            self.send_body(render_page(csv_text=csv_text, error=str(error)),
                           "text/html; charset=utf-8", status=400)
            return

        if self.path.startswith("/download/"):
            result = audit_rows(rows)
            kind = self.path.rsplit("/", 1)[-1]
            if kind == "clean":
                self.send_body(clean_csv(result), "text/csv; charset=utf-8",
                               filename="dukaan-clean.csv")
            elif kind == "quarantine":
                self.send_body(quarantine_csv(result), "text/csv; charset=utf-8",
                               filename="dukaan-held-back.csv")
            elif kind == "report":
                import json
                self.send_body(json.dumps(audit_report(rows, result), indent=2),
                               "application/json", filename="dukaan-report.json")
            else:
                self.send_body("Not found", "text/plain", status=404)
            return

        reason_filter = fields.get("reason_filter", [""])[0]
        self.send_body(render_page(render_report(rows, reason_filter), csv_text),
                       "text/html; charset=utf-8")

    def log_message(self, *args):
        pass  # never log uploaded customer data


def main():
    port = int(os.environ.get("PORT", "8000"))
    host = "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1"
    print(f"Dukaan Data Audit at http://{host}:{port}")
    ThreadingHTTPServer((host, port), AuditHandler).serve_forever()


if __name__ == "__main__":
    main()
