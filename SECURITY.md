# Security

Uploaded CSVs are processed in memory and never stored or logged.
Uploads are capped at 5 MB, product names are escaped in the page,
and CSV exports neutralise spreadsheet formula injection.

Found a problem? Open a GitHub issue without attaching real customer
data. A small made-up CSV that shows the issue is enough.
