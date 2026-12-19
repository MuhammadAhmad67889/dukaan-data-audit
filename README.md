# Dukaan Data Audit

Checks a shop's sales CSV and flags the rows that look wrong, with the
reason kept on each row. Nothing is deleted silently.

Demo data is the UCI Online Retail set (UK sales, CC BY 4.0), labelled
as demo data. It is not Pakistani sales data.

Run the tests: `python3 -m unittest`

Or use the web page: `python3 web.py`, then open
http://127.0.0.1:8000, pick a sales CSV (or paste it) and run the
audit. The page shows clean vs held-back counts, the money
reconciliation, clean-only customer and product totals, and the
held-back rows with their reasons. It is a local demo for now, not
deployed yet.

Run it on a sales file:

`python3 audit.py sales.csv quarantine.csv`

That prints how many rows are clean and how many were held back, with a
count per reason, and writes the held-back rows to `quarantine.csv` with
their reasons in an extra column so they can be fixed and re-imported.
It also prints revenue, orders, customers, repeat customers, and average
order value from the clean rows only, so held-back rows never inflate
the sales numbers. A short reconciliation puts raw revenue beside clean
revenue, so the money held back is explained instead of disappearing,
each customer's clean total is listed biggest first, and so is each
product's clean revenue and units, so a duplicate or cancellation
cannot make a product look like a best seller.
