# Dukaan Data Audit

Audit first. Trust your numbers.

Checks a shop's sales CSV and flags the rows that look wrong, with the
reason kept on each row. Nothing is deleted silently: clean rows power
the sales numbers, held-back rows stay visible so they can be fixed
and re-imported.

![Audit report](docs/report.png)

## Run it

Web page: `python3 web.py`, then open http://127.0.0.1:8000. Pick a
CSV file or paste one, run the audit, filter held-back rows by reason,
and download the clean rows, the held-back rows, or a JSON report.
Files are processed in memory and never stored. Limit 5 MB.

Command line, same engine so both always agree:

`python3 audit.py sales.csv quarantine.csv --clean clean.csv --report report.json`

Exit codes: 0 balanced, 2 the file cannot be audited, 3 some rows had
no readable quantity or price so the reconciliation is incomplete.

Tests: `python3 -m unittest` (76 tests, no dependencies beyond
Python 3.10+).

Deploy: import the repo into Vercel (the WSGI entry point is
`api/index.py`, routes are in `vercel.json`) or use the free Render
service in `render.yaml`. No environment variables, no database.

## How it works

```
CSV text ──> ingestion ──> rules ──> clean rows ──> metrics + RFM
 (web/CLI)   aliases,      every row    held-back ──> reasons,
             delimiters    lands once   reconciliation, exports
```

Every row is clean or held back, exactly once. A row can carry several
reasons: cancelled invoice (invoice number like C536379, the UCI
convention), negative or zero quantity, missing customer, missing
invoice, zero/negative price, unreadable quantity/price/date, a row
with missing or extra fields, or an exact duplicate of an earlier row.
Same invoice and product with different values is a normal repeated
line, not a duplicate.

Money is Decimal, rounded to cents per line. Prices with a currency
symbol, thousands separators, or a decimal comma (12,50) are read;
malformed groupings are flagged, not guessed. The reconciliation sums
raw, clean and held-back revenue independently and shows the
difference: raw = clean + held back, or it says incomplete when a row
has no readable money value.

Revenue, orders (one invoice each), customers, products, monthly
revenue and RFM segments use clean rows only, so a duplicate or
cancellation cannot fake a best seller. RFM recency counts back from
the day after the newest clean order in the file, and segments need at
least five dated customers; on a tiny file the numbers show without a
segment. Exports neutralise spreadsheet formula injection, uploads are
rate-limited, and the page sends a strict content security policy.

Decisions worth knowing: zero dependencies on purpose, so there is
nothing to audit but this code; one engine for web and CLI, so they
cannot disagree; no stored history, because shop data should not sit
on a demo server. Slash dates are read month-first (01/02/2026 is
2 January), matching the UCI export.

## Demo data and real results

Demo data is the UCI Online Retail set (UK sales, Dec 2010 to Dec
2011, CC BY 4.0, https://archive.ics.uci.edu/dataset/352/online+retail).
It is labelled demo data and is not Pakistani sales data.
`data/uci-sample.csv` holds the first 200 rows; `data/uci-aggregates.json`
holds aggregates computed by running this audit over all 541,909 rows:
392,692 clean, 149,217 held back (135,080 missing customer, 9,288
cancellations, 5,268 exact duplicates), clean revenue 8,887,208.89 of
9,747,747.93 raw, difference 0.00, 18,532 clean orders, 4,338
customers, 65.6% repeat. Currency is whatever the file uses; the UCI
set is pounds.

On a small cloud VM, parsing and auditing a 4.9 MB, 70,000-row file
takes about 5 seconds; the 5 MB cap keeps a single request bounded.

## Limits

One file at a time, no accounts, no stored history. Column names must
match the UCI shape or a known alias (the page lists them); unknown
layouts are reported, not guessed. Dates are read in common formats,
with the timezone taken as written. Very large exports should be
split by period before auditing.
