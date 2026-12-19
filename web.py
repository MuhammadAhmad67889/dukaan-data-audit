"""Web page for the Dukaan audit, same engine as the command line.

Upload or paste a sales CSV and see clean vs held back, the money
reconciliation, clean-only customer/product/RFM numbers, and the
held-back rows with plain reasons. Downloads re-run the same audit.

Data is processed in memory and never stored. Local run:
`python3 web.py`, then open http://127.0.0.1:8000
On a host, set PORT and it binds 0.0.0.0.

The app is plain WSGI (`application`) with no dependencies, so the
same code runs under wsgiref locally and on a WSGI host such as
Vercel's Python runtime (see api/index.py).
"""

import gzip
import html
import json
import os
import threading
import time
from collections import deque
from socketserver import ThreadingMixIn
from urllib.parse import parse_qs
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from audit import (
    COLUMN_ALIASES,
    REASON_LABELS,
    REQUIRED_COLUMNS,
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
GZIP_MIN_BYTES = 1024  # below this, compression costs more than it saves

# The page inlines its CSS (no build step, works offline), so style-src
# needs 'unsafe-inline'. Scripts live at /app.js instead, which lets
# script-src stay 'self' with no inline-script exception.
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self'; style-src 'unsafe-inline'; "
    "img-src 'self'; connect-src 'self'; form-action 'self'; "
    "base-uri 'none'; frame-ancestors 'none'; object-src 'none'"
)
SECURITY_HEADERS = [
    ("Content-Security-Policy", CONTENT_SECURITY_POLICY),
    ("X-Frame-Options", "DENY"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
    ("Permissions-Policy",
     "camera=(), microphone=(), geolocation=(), payment=(), usb=()"),
    ("Cross-Origin-Opener-Policy", "same-origin"),
    ("Cross-Origin-Resource-Policy", "same-origin"),
    # Plain name only: never advertise server or Python versions.
    ("Server", "Dukaan"),
]
NO_STORE = "no-store"  # anything built from an uploaded file
PUBLIC_CACHE = "public, max-age=3600"  # sample data and app.js only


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
    status = ("Balanced: every readable amount is accounted for."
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


def reason_label(code):
    # Unknown codes (newer audit rules) show as-is rather than crashing.
    return REASON_LABELS.get(code, code)


def reason_breakdown(summary):
    if not summary["reasons"]:
        return section("Why rows were held back",
                       '<p class="mt-2 text-sm">Nothing was held back.</p>')
    lines = [
        (reason_label(reason), f"{count} row(s)")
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
        # Exact value for screen readers; the bar itself is decoration.
        f'<span class="sr-only">{esc(m["month"])}: clean revenue '
        f'{money(m["revenue"])}</span>'
        f'<span class="w-16 tabular-nums" aria-hidden="true">{esc(m["month"])}</span>'
        '<span class="h-3 flex-1 rounded bg-stone-100" aria-hidden="true">'
        f'<span class="block h-3 rounded bg-teal-700" '
        f'style="width:{max(1, round(100 * float(m["revenue"] / biggest)))}%"></span></span>'
        f'<span class="w-24 text-right tabular-nums" aria-hidden="true">'
        f'{money(m["revenue"])}</span></li>'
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
        f'{esc(reason_label(code))}</option>'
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
        reasons = "; ".join(reason_label(r) for r in item["reasons"])
        rows += (f'<tr class="border-t border-stone-100 text-sm">'
                 f'<td class="px-2 py-1.5 text-stone-500">{item["source_row"]}</td>'
                 f"{cells}"
                 f'<td class="px-2 py-1.5 text-red-800">{esc(reasons)}</td></tr>')
    capped = (f'<p class="mt-2 text-sm text-stone-500">Showing first '
              f'{MAX_TABLE_ROWS} of {len(shown)}; the download has every row.</p>'
              if len(shown) > MAX_TABLE_ROWS else "")
    headings = "".join(
        f'<th scope="col" class="px-2 py-1.5">{name}</th>'
        for name in ("Row", "Invoice", "Product", "Qty", "Price",
                     "Customer", "Why held back"))
    body = (
        '<form method="post" class="mt-3 flex flex-wrap items-center gap-2">'
        '<label class="text-sm" for="reason_filter">Filter</label>'
        f'<select id="reason_filter" name="reason_filter" '
        f'class="rounded-md border border-stone-300 px-2 py-1 text-sm">{options}</select>'
        '<button class="rounded-md bg-stone-800 px-3 py-1 text-sm text-white">'
        "Apply</button></form>"
        '<div class="mt-2 overflow-x-auto"><table class="w-full text-left">'
        '<caption class="sr-only">Held-back rows with the reason each '
        "row was kept out of the clean numbers</caption>"
        f'<thead><tr class="text-sm text-stone-500">{headings}</tr></thead>'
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


def column_help():
    """Expected header row, generated from the engine's own column map
    so the help can never drift from what the audit actually accepts."""
    items = ""
    for column in REQUIRED_COLUMNS:
        aliases = sorted(alias for alias, canonical in COLUMN_ALIASES.items()
                         if canonical == column)
        also = (f' <span class="text-stone-500">(also accepted: '
                f'{esc(", ".join(aliases))})</span>' if aliases else "")
        items += f"<li><code>{esc(column)}</code>{also}</li>"
    return (
        '<details class="mt-3 text-sm">'
        '<summary class="cursor-pointer font-medium">'
        "What columns does the CSV need?</summary>"
        '<p class="mt-2 text-stone-600">The first row must name these '
        "columns. Extra columns are kept but ignored by the numbers.</p>"
        f'<ul class="mt-2 list-disc pl-5">{items}</ul></details>'
    )


# Served from /app.js so the CSP can keep script-src 'self'.
APP_JS = """\
// Reading the file in the browser keeps the server simple: the audit
// only ever receives CSV text, whichever way it was supplied.
const box = document.getElementById('csv_text');
const form = document.getElementById('audit_form');
const status = document.getElementById('form_status');

function showProblem(message) {
  status.textContent = message;
  status.hidden = !message;
}

document.getElementById('csv_file').addEventListener('change', async (event) => {
  const file = event.target.files[0];
  if (!file) return;
  try {
    box.value = await file.text();
    showProblem('');
  } catch (error) {
    showProblem('That file could not be read. Try picking it again, ' +
                'or paste the CSV text instead.');
  }
});

document.getElementById('sample_button').addEventListener('click', async () => {
  try {
    const response = await fetch('/sample.csv');
    if (!response.ok) throw new Error('sample unavailable');
    box.value = await response.text();
    showProblem('');
  } catch (error) {
    showProblem('The demo sample could not be loaded. Check your ' +
                'connection and try again, or paste your own CSV.');
  }
});

// Loading state: a big audit takes a moment, so say so and stop a
// second click sending it twice. Buttons are disabled a tick later
// so the submission that is already starting is not cancelled.
form.addEventListener('submit', (event) => {
  const button = event.submitter;
  form.setAttribute('aria-busy', 'true');
  if (button) {
    button.dataset.originalText = button.textContent;
    button.textContent = 'Working\\u2026';
  }
  setTimeout(() => {
    form.querySelectorAll('button').forEach((item) => { item.disabled = true; });
  }, 0);
});

// Back/forward cache can restore the page mid-"Working" state.
window.addEventListener('pageshow', () => {
  form.removeAttribute('aria-busy');
  form.querySelectorAll('button').forEach((item) => {
    item.disabled = false;
    if (item.dataset.originalText) item.textContent = item.dataset.originalText;
  });
});

// After an audit, move focus to the report heading so keyboard and
// screen-reader users land on the result instead of the top.
const reportHeading = document.getElementById('report_heading');
if (reportHeading) reportHeading.focus();
"""


def render_page(report_html="", csv_text="", error=""):
    error_html = (
        f'<div role="alert" class="mt-4 rounded-lg bg-red-50 p-4 text-sm '
        f'text-red-900 ring-1 ring-red-200">{esc(error)}</div>' if error else "")
    # The report region announces itself and takes focus (via app.js)
    # so the result is found without hunting down the page.
    report_block = (
        '<div id="report" role="region" aria-live="polite" '
        'aria-labelledby="report_heading" class="mt-4">'
        '<h2 id="report_heading" tabindex="-1" class="text-xl font-semibold">'
        f"Audit report</h2><div class=\"mt-2\">{report_html}</div></div>"
        if report_html else "")
    return rf"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Dukaan Data Audit</title>
<style>
/* Utility layer for the classes used below, inlined so the page is
   styled offline and on any host without a CDN or a build step.
   This inline CSS is why the CSP allows style-src 'unsafe-inline'. */
* {{ box-sizing: border-box; }}
body {{ margin:0; font-family: Inter, system-ui, -apple-system, "Segoe UI", sans-serif; }}
h1,h2,p,ul {{ margin:0; }} ul {{ list-style:none; padding:0; }}
button,input,select,textarea {{ font:inherit; cursor:pointer; }}
textarea {{ cursor:text; }}
button:disabled {{ opacity:.6; cursor:wait; }}
[hidden] {{ display:none !important; }}
:focus-visible {{ outline:2px solid #0f766e; outline-offset:2px; }}
.skip-link {{ position:absolute; left:-9999px; top:0; background:#fff;
  color:#115e59; padding:.5rem 1rem; z-index:10; }}
.skip-link:focus {{ left:0; }}
@media (prefers-reduced-motion: reduce) {{ * {{ transition:none !important; }} }}
.antialiased{{-webkit-font-smoothing:antialiased}}
.bg-\[\#faf8f4\]{{background:#faf8f4}}.bg-white{{background:#fff}}
.bg-stone-100{{background:#f5f5f4}}.bg-stone-800{{background:#292524}}
.bg-teal-700{{background:#0f766e}}.bg-teal-800{{background:#115e59}}
.bg-red-50{{background:#fef2f2}}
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
.pl-5{{padding-left:1.25rem}}
.mt-1{{margin-top:.25rem}}.mt-2{{margin-top:.5rem}}.mt-3{{margin-top:.75rem}}
.mt-4{{margin-top:1rem}}.mt-5{{margin-top:1.25rem}}.mt-6{{margin-top:1.5rem}}
.border{{border:1px solid}}.border-t{{border-top:1px solid}}
.border-stone-100{{border-color:#f5f5f4}}.border-stone-300{{border-color:#d6d3d1}}
.divide-y>*+*{{border-top:1px solid #f5f5f4}}
.ring-1{{box-shadow:0 0 0 1px var(--ring,#e7e5e4)}}
.ring-stone-200{{--ring:#e7e5e4}}.ring-stone-300{{--ring:#d6d3d1}}
.ring-red-200{{--ring:#fecaca}}
.rounded{{border-radius:.25rem}}.rounded-md{{border-radius:.375rem}}.rounded-lg{{border-radius:.5rem}}
.overflow-x-auto{{overflow-x:auto}}
.cursor-pointer{{cursor:pointer}}.list-disc{{list-style:disc}}
.font-bold{{font-weight:700}}.font-semibold{{font-weight:600}}.font-medium{{font-weight:500}}
.font-mono{{font-family:ui-monospace,monospace}}.tabular-nums{{font-variant-numeric:tabular-nums}}
.text-xs{{font-size:.75rem}}.text-sm{{font-size:.875rem}}.text-xl{{font-size:1.25rem}}
.text-2xl{{font-size:1.5rem}}.text-3xl{{font-size:1.875rem}}
.text-center{{text-align:center}}.text-left{{text-align:left}}.text-right{{text-align:right}}
.tracking-wide{{letter-spacing:.025em}}
.text-white{{color:#fff}}.text-stone-400{{color:#a8a29e}}
/* stone-500 darkened from #78716c (4.52:1 on #faf8f4, 4.4:1 on
   stone-100) to #6b6560: 5.42:1 / 5.74:1 on white, safely over 4.5:1. */
.text-stone-500{{color:#6b6560}}
.text-stone-600{{color:#57534e}}.text-stone-900{{color:#1c1917}}
.text-teal-800{{color:#115e59}}.text-red-800{{color:#991b1b}}
.text-red-900{{color:#7f1d1d}}.text-amber-800{{color:#92400e}}
.sr-only{{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0)}}
@media (min-width:768px){{.md\:grid-cols-2{{grid-template-columns:repeat(2,1fr)}}
.md\:grid-cols-3{{grid-template-columns:repeat(3,1fr)}}.md\:p-8{{padding:2rem}}}}
</style>
</head>
<body class="bg-[#faf8f4] text-stone-900 antialiased">
<a class="skip-link" href="#main">Skip to main content</a>
<main id="main" tabindex="-1" class="mx-auto max-w-5xl p-4 md:p-8">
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
<form id="audit_form" method="post" class="mt-5 rounded-lg bg-white p-4 ring-1 ring-stone-200">
<label class="text-sm font-medium" for="csv_file">Pick a CSV file, or paste below</label>
<input id="csv_file" type="file" accept=".csv,text/csv" class="mt-1 block text-sm">
{column_help()}
<label class="sr-only" for="csv_text">Sales CSV text</label>
<textarea id="csv_text" name="csv_text" rows="8" spellcheck="false"
class="mt-3 w-full rounded-md border border-stone-300 p-2 font-mono text-xs"
placeholder="InvoiceNo,StockCode,Description,Quantity,InvoiceDate,UnitPrice,CustomerID,Country">{esc(csv_text)}</textarea>
<p id="form_status" role="alert" hidden
class="mt-3 rounded-lg bg-red-50 p-4 text-sm text-red-900 ring-1 ring-red-200"></p>
<div class="mt-3 flex flex-wrap gap-2">
<button id="run_button" class="rounded-md bg-teal-800 px-4 py-2 text-sm font-medium text-white hover:bg-teal-900">
Run the audit</button>
<button type="button" id="sample_button"
class="rounded-md bg-white px-4 py-2 text-sm ring-1 ring-stone-300 hover:bg-stone-50">
Load the demo sample</button>
</div>
{report_block}
</form>
<footer class="mt-6 text-sm text-stone-500">
<p>An order is one invoice. Revenue, customers, products and RFM use clean
rows only. The command line runs the same engine, so both always agree.</p>
</footer>
</main>
<script src="/app.js" defer></script>
</body>
</html>"""


class RateLimiter:
    """Fixed allowance per client IP over a rolling minute, in memory.

    One process only: on a multi-instance host each instance counts
    separately, which is fine for stopping casual abuse of a demo.
    The clock is injectable so tests never sleep.
    """

    def __init__(self, limit=30, window_seconds=60, clock=time.monotonic):
        self.limit = limit
        self.window_seconds = window_seconds
        self.clock = clock
        self.hits = {}
        self.lock = threading.Lock()

    def retry_after(self, client_ip):
        """0 when the request may proceed, else seconds to wait."""
        now = self.clock()
        cutoff = now - self.window_seconds
        with self.lock:
            if len(self.hits) > 10000:  # bound memory under IP churn
                self.hits = {ip: times for ip, times in self.hits.items()
                              if times and times[-1] > cutoff}
            times = self.hits.setdefault(client_ip, deque())
            while times and times[0] <= cutoff:
                times.popleft()
            if len(times) >= self.limit:
                return max(1, int(times[0] + self.window_seconds - now) + 1)
            times.append(now)
            return 0


STATUS_TEXT = {
    200: "200 OK", 400: "400 Bad Request", 404: "404 Not Found",
    405: "405 Method Not Allowed", 413: "413 Payload Too Large",
    429: "429 Too Many Requests",
}
GET_PATHS = ("/", "/healthz", "/sample.csv", "/app.js")
DOWNLOAD_KINDS = ("clean", "quarantine", "report")
GZIP_TYPES = ("text/html", "text/csv", "application/json", "text/javascript")


def plain_response(status, message, extra_headers=()):
    return status, [("Content-Type", "text/plain; charset=utf-8"),
                    ("Cache-Control", NO_STORE), *extra_headers], \
        message.encode("utf-8")


def html_response(body, status=200, cache=NO_STORE):
    return status, [("Content-Type", "text/html; charset=utf-8"),
                    ("Cache-Control", cache)], body.encode("utf-8")


def handle_get(path):
    if path == "/healthz":
        return 200, [("Content-Type", "application/json"),
                     ("Cache-Control", NO_STORE)], b'{"status": "ok"}'
    if path == "/app.js":
        return 200, [("Content-Type", "text/javascript; charset=utf-8"),
                     ("Cache-Control", PUBLIC_CACHE)], APP_JS.encode("utf-8")
    if path == "/sample.csv":
        text = sample_csv_text()
        if not text:
            return plain_response(404, "The demo sample is not available.")
        return 200, [("Content-Type", "text/csv; charset=utf-8"),
                     ("Cache-Control", PUBLIC_CACHE)], text.encode("utf-8")
    # The empty form holds no user data; let browsers revalidate it.
    return html_response(render_page(), cache="no-cache")


def handle_post(path, fields):
    csv_text = fields.get("csv_text", [""])[0]
    try:
        rows = parse_csv_text(csv_text)
    except AuditInputError as error:
        return html_response(render_page(csv_text=csv_text, error=str(error)),
                             status=400)
    if path.startswith("/download/"):
        kind = path.rsplit("/", 1)[-1]
        result = audit_rows(rows)
        if kind == "clean":
            body, filename = clean_csv(result), "dukaan-clean.csv"
            content_type = "text/csv; charset=utf-8"
        elif kind == "quarantine":
            body, filename = quarantine_csv(result), "dukaan-held-back.csv"
            content_type = "text/csv; charset=utf-8"
        else:  # report; kind was validated before the body was read
            body = json.dumps(audit_report(rows, result), indent=2)
            filename, content_type = "dukaan-report.json", "application/json"
        return 200, [("Content-Type", content_type),
                     ("Cache-Control", NO_STORE),
                     ("Content-Disposition",
                      f'attachment; filename="{filename}"')], \
            body.encode("utf-8")
    reason_filter = fields.get("reason_filter", [""])[0]
    return html_response(render_page(render_report(rows, reason_filter),
                                     csv_text))


def read_post_fields(environ):
    """Return (fields, error_response). Exactly one of them is set."""
    raw_length = environ.get("CONTENT_LENGTH") or ""
    if raw_length == "":
        length = 0  # no body declared; the audit reports empty input
    else:
        try:
            length = int(raw_length)
        except ValueError:
            length = -1
    if length < 0:
        return None, plain_response(
            400, "Bad request: the Content-Length header is not valid.")
    if length > MAX_UPLOAD_BYTES:
        return None, html_response(render_page(error=(
            f"That file is over the {MAX_UPLOAD_BYTES // (1024 * 1024)} MB "
            "limit. Split the export or audit a shorter period.")), status=413)
    body = environ["wsgi.input"].read(length) if length else b""
    try:
        text = body.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None, html_response(render_page(error=(
            "That file is not UTF-8 text. Export it as CSV (UTF-8) "
            "and try again.")), status=400)
    return parse_qs(text), None


def accepts_gzip(environ):
    for part in (environ.get("HTTP_ACCEPT_ENCODING") or "").split(","):
        name, _, params = part.strip().partition(";")
        if name.strip().lower() == "gzip" and "q=0" not in params.replace(" ", ""):
            return True
    return False


def dispatch(environ, limiter):
    method = (environ.get("REQUEST_METHOD") or "GET").upper()
    path = environ.get("PATH_INFO") or "/"

    if method in ("GET", "HEAD"):
        if path in GET_PATHS:
            return handle_get(path)
        if path.startswith("/download/"):
            return plain_response(405, "Downloads need a POST with the CSV.",
                                  [("Allow", "POST")])
        return plain_response(404, "Not found")
    if method != "POST":
        return plain_response(405, "Method not allowed.",
                              [("Allow", "GET, HEAD, POST")])

    # Rate limit first, keyed on the real peer address. X-Forwarded-For
    # is client-controlled unless a trusted proxy strips it, so it is
    # deliberately ignored here.
    wait = limiter.retry_after(environ.get("REMOTE_ADDR") or "unknown")
    if wait:
        return plain_response(
            429, "Too many requests. Please wait a minute and try again.",
            [("Retry-After", str(wait))])
    is_download = path.startswith("/download/")
    if path != "/" and not (is_download
                            and path.rsplit("/", 1)[-1] in DOWNLOAD_KINDS):
        return plain_response(404, "Not found")
    fields, error = read_post_fields(environ)
    if error:
        return error
    return handle_post(path, fields)


def make_application(limiter=None):
    """Build the WSGI callable; tests pass their own rate limiter."""
    limiter = limiter or RateLimiter()

    def application(environ, start_response):
        status, headers, body = dispatch(environ, limiter)
        headers = SECURITY_HEADERS + headers
        content_type = dict(headers).get("Content-Type", "")
        if (len(body) > GZIP_MIN_BYTES and accepts_gzip(environ)
                and content_type.startswith(GZIP_TYPES)):
            body = gzip.compress(body)
            headers.append(("Content-Encoding", "gzip"))
        if content_type.startswith(GZIP_TYPES):
            headers.append(("Vary", "Accept-Encoding"))
        headers.append(("Content-Length", str(len(body))))
        start_response(STATUS_TEXT[status], headers)
        if (environ.get("REQUEST_METHOD") or "").upper() == "HEAD":
            return [b""]  # same headers as GET, no body
        return [body]

    return application


application = make_application()


class AuditRequestHandler(WSGIRequestHandler):
    server_version = "Dukaan"  # no version numbers in the Server header
    sys_version = ""
    timeout = 30  # seconds; a stalled client cannot hold a thread forever

    def log_message(self, *args):
        pass  # never log uploaded customer data


class ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


def main():
    port = int(os.environ.get("PORT", "8000"))
    host = "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1"
    print(f"Dukaan Data Audit at http://{host}:{port}")
    with make_server(host, port, application,
                     server_class=ThreadingWSGIServer,
                     handler_class=AuditRequestHandler) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
