# Dukaan Data Audit

Audit first. Trust your numbers.

Checks a shop's sales CSV and flags the rows that look wrong, with the
reason kept on each row. Nothing is deleted silently: clean rows power
the sales numbers, held-back rows stay visible so they can be fixed
and re-imported.

## Run it

Web page: `python3 web.py`, then open http://127.0.0.1:8000. Pick a
CSV file or paste one, run the audit, filter held-back rows by reason,
and download the clean rows, the held-back rows, or a JSON report.
Files are processed in memory and never stored. Limit 5 MB.

Command line, same engine so both always agree:

`python3 audit.py sales.csv quarantine.csv --clean clean.csv --report report.json`

Exit codes: 0 balanced, 2 the file cannot be audited, 3 some rows had
no readable quantity or price so the reconciliation is incomplete.

Tests: `python3 -m unittest`

No dependencies beyond Python 3.10+.

## How it works

Every row is clean or held back, exactly once. A row can carry several
reasons: cancelled invoice (invoice number starting with C, the UCI
convention), negative or zero quantity, missing customer, missing
invoice, zero/negative price, unreadable quantity/price/date, or an
exact duplicate of an earlier row. Same invoice and product with
different values is a normal repeated line, not a duplicate.

Money is Decimal, rounded to cents per line. The reconciliation sums
raw, clean and held-back revenue independently and shows the
difference: raw = clean + held back, or it says incomplete when a row
has no readable money value.

Revenue, orders (one invoice each), customers, products, monthly
revenue and RFM segments use clean rows only, so a duplicate or
cancellation cannot fake a best seller. RFM recency counts back from
the day after the newest clean order in the file, and segments need at
least five dated customers; on a tiny file the numbers show without a
segment. Exports neutralise spreadsheet formula injection.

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

## Limits

One file at a time, no accounts, no stored history. Column names must
match the UCI shape or a known alias; unknown layouts are reported,
not guessed. Dates are read in a few common formats. Deployment is
prepared for a free Python web host (`render.yaml`, health check at
`/healthz`); styling is inlined, so the page works offline too.
