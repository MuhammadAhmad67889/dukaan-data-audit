import gzip
import io
import unittest
from urllib.parse import urlencode

from web import (
    MAX_UPLOAD_BYTES,
    AuditRequestHandler,
    RateLimiter,
    held_back_table,
    make_application,
    month_bars,
    parse_csv_text,
    render_page,
    render_report,
)

HEADER = "InvoiceNo,StockCode,Description,Quantity,InvoiceDate,UnitPrice,CustomerID,Country"
GOOD_CSV = HEADER + "\n1001,A1,Lantern,2,2026-12-01,5.00,17850,UK\n"


def call(app, method="GET", path="/", body=b"", headers=None,
         remote_addr="203.0.113.7", content_length="auto"):
    """Call a WSGI app directly; returns (status, headers dict, body)."""
    environ = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "REMOTE_ADDR": remote_addr,
        "wsgi.input": io.BytesIO(body),
    }
    if content_length == "auto":
        if body:
            environ["CONTENT_LENGTH"] = str(len(body))
    elif content_length is not None:
        environ["CONTENT_LENGTH"] = content_length
    for name, value in (headers or {}).items():
        environ["HTTP_" + name.upper().replace("-", "_")] = value
    captured = {}

    def start_response(status, response_headers):
        captured["status"] = status
        captured["headers"] = dict(response_headers)

    chunks = app(environ, start_response)
    return captured["status"], captured["headers"], b"".join(chunks)


def post_csv(app, path="/", csv_text=GOOD_CSV, **kwargs):
    body = urlencode({"csv_text": csv_text}).encode("utf-8")
    return call(app, "POST", path, body=body, **kwargs)


class WebReportTests(unittest.TestCase):
    def test_report_shows_clean_and_held_back(self):
        rows = parse_csv_text(
            HEADER + "\n"
            "1001,A1,Lantern,2,2026-12-01,5.00,17850,UK\n"
            "C1002,A1,Lantern,-2,2026-12-01,5.00,17850,UK\n"
        )
        page = render_report(rows)
        self.assertIn("Clean rows", page)
        self.assertIn("Held back", page)
        self.assertIn("cancellation", page)
        self.assertIn("10.00", page)

    def test_report_escapes_product_names(self):
        rows = parse_csv_text(
            HEADER + "\n1001,A1,<script>alert(1)</script>,1,2026-12-01,5.00,17850,UK\n"
        )
        page = render_report(rows)
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn("&lt;script&gt;", page)

    def test_page_has_the_form(self):
        page = render_page()
        self.assertIn("Run the audit", page)
        self.assertIn('name="csv_text"', page)


class WebSafetyTests(unittest.TestCase):
    def test_report_shows_reconciliation_and_downloads(self):
        rows = parse_csv_text(
            HEADER + "\n1001,A1,Lantern,2,2026-12-01,5.00,17850,UK\n")
        page = render_report(rows)
        self.assertIn("Can I trust these numbers?", page)
        self.assertIn("Balanced", page)
        self.assertIn("/download/quarantine", page)
        self.assertIn("Dataset fingerprint", page)

    def test_reason_filter(self):
        rows = parse_csv_text(
            HEADER + "\n"
            "C1,A1,Lantern,-2,2026-12-01,5.00,17850,UK\n"
            "1002,A1,Lantern,2,2026-12-01,5.00,,UK\n")
        page = render_report(rows, reason_filter="missing_customer")
        self.assertIn("Customer ID is missing", page)
        self.assertNotIn("Cancelled invoice</td>", page)

    def test_unknown_reason_code_shows_as_is(self):
        # A newer audit rule (e.g. partial_row) must not break the page
        # before its label lands.
        page = held_back_table([{
            "source_row": 2,
            "row": {"InvoiceNo": "1001", "Description": "Lantern"},
            "reasons": ["partial_row", "some_future_code"],
        }])
        self.assertIn("some_future_code", page)


class AccessibilityTests(unittest.TestCase):
    def test_skip_link_and_external_script(self):
        page = render_page()
        self.assertIn('class="skip-link" href="#main"', page)
        self.assertIn('<main id="main"', page)
        self.assertIn('<script src="/app.js" defer></script>', page)
        self.assertNotIn("<script>", page)  # no inline script: CSP stays strict

    def test_column_help_lists_columns_and_aliases(self):
        page = render_page()
        self.assertIn("What columns does the CSV need?", page)
        self.assertIn("<code>InvoiceNo</code>", page)
        self.assertIn("order_id", page)
        self.assertIn("sku", page)

    def test_report_region_is_announced_and_focusable(self):
        page = render_page(report_html="<p>done</p>")
        self.assertIn('aria-live="polite"', page)
        self.assertIn('id="report_heading" tabindex="-1"', page)

    def test_table_caption_and_column_scopes(self):
        rows = parse_csv_text(
            HEADER + "\nC1,A1,Lantern,-2,2026-12-01,5.00,17850,UK\n")
        page = render_report(rows)
        self.assertIn("<caption", page)
        self.assertEqual(page.count('scope="col"'), 7)

    def test_month_bars_have_exact_text_for_screen_readers(self):
        from decimal import Decimal
        page = month_bars([{"month": "2026-12", "revenue": Decimal("10.00")}])
        self.assertIn('class="sr-only">2026-12: clean revenue 10.00</span>', page)
        self.assertIn('aria-hidden="true"', page)


class WsgiTests(unittest.TestCase):
    def setUp(self):
        self.app = make_application(RateLimiter())

    def assert_security_headers(self, headers):
        csp = headers["Content-Security-Policy"]
        self.assertIn("default-src 'self'", csp)
        self.assertIn("script-src 'self'", csp)
        self.assertNotIn("script-src 'unsafe-inline'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertIn("camera=()", headers["Permissions-Policy"])
        self.assertEqual(headers["Server"], "Dukaan")  # no version details

    def test_get_home(self):
        status, headers, body = call(self.app)
        self.assertEqual(status, "200 OK")
        self.assertIn(b"Run the audit", body)
        self.assert_security_headers(headers)

    def test_post_audit_report_is_no_store(self):
        status, headers, body = post_csv(self.app)
        self.assertEqual(status, "200 OK")
        self.assertIn(b"Audit report", body)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assert_security_headers(headers)

    def test_downloads_are_no_store_attachments(self):
        for kind, filename in (("clean", "dukaan-clean.csv"),
                               ("quarantine", "dukaan-held-back.csv"),
                               ("report", "dukaan-report.json")):
            status, headers, body = post_csv(self.app, f"/download/{kind}")
            self.assertEqual(status, "200 OK", kind)
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertIn(filename, headers["Content-Disposition"])
            self.assertTrue(body)

    def test_sample_csv_is_publicly_cacheable(self):
        status, headers, body = call(self.app, path="/sample.csv")
        self.assertEqual(status, "200 OK")
        self.assertTrue(headers["Cache-Control"].startswith("public"))
        self.assertIn(b"InvoiceNo", body)

    def test_app_js_has_loading_and_sample_error_handling(self):
        status, headers, body = call(self.app, path="/app.js")
        self.assertEqual(status, "200 OK")
        self.assertIn("text/javascript", headers["Content-Type"])
        self.assertIn(b"Working", body)
        self.assertIn(b"disabled = true", body)
        self.assertIn(b"demo sample could not be loaded", body)
        self.assertIn(b"report_heading", body)

    def test_head_matches_get_headers_without_body(self):
        get_status, get_headers, get_body = call(self.app)
        status, headers, body = call(self.app, method="HEAD")
        self.assertEqual(status, get_status)
        self.assertEqual(body, b"")
        self.assertEqual(headers["Content-Length"], str(len(get_body)))

    def test_other_methods_are_405(self):
        status, headers, _ = call(self.app, method="PUT")
        self.assertEqual(status, "405 Method Not Allowed")
        self.assertEqual(headers["Allow"], "GET, HEAD, POST")
        self.assert_security_headers(headers)
        status, headers, _ = call(self.app, path="/download/clean")
        self.assertEqual(status, "405 Method Not Allowed")
        self.assertEqual(headers["Allow"], "POST")

    def test_unknown_path_is_404_with_security_headers(self):
        status, headers, _ = call(self.app, path="/nope")
        self.assertEqual(status, "404 Not Found")
        self.assert_security_headers(headers)

    def test_oversized_upload_is_413(self):
        status, headers, _ = call(
            self.app, "POST", "/", body=b"",
            content_length=str(MAX_UPLOAD_BYTES + 1))
        self.assertEqual(status, "413 Payload Too Large")
        self.assertEqual(headers["Cache-Control"], "no-store")

    def test_negative_and_invalid_content_length_are_400(self):
        for value in ("-5", "banana"):
            status, _, _ = call(self.app, "POST", "/", content_length=value)
            self.assertEqual(status, "400 Bad Request", value)

    def test_missing_content_length_does_not_crash(self):
        status, _, body = call(self.app, "POST", "/", content_length=None)
        self.assertEqual(status, "400 Bad Request")  # empty CSV, plain error
        self.assertIn(b"role=\"alert\"", body)

    def test_gzip_when_accepted_and_body_is_large(self):
        _, plain_headers, plain = call(self.app)
        status, headers, body = call(
            self.app, headers={"Accept-Encoding": "gzip"})
        self.assertEqual(status, "200 OK")
        self.assertEqual(headers["Content-Encoding"], "gzip")
        self.assertEqual(headers["Vary"], "Accept-Encoding")
        self.assertEqual(gzip.decompress(body), plain)
        self.assertNotIn("Content-Encoding", plain_headers)

    def test_no_gzip_for_small_bodies_or_refusals(self):
        _, headers, _ = call(self.app, path="/healthz",
                             headers={"Accept-Encoding": "gzip"})
        self.assertNotIn("Content-Encoding", headers)
        _, headers, _ = call(self.app,
                             headers={"Accept-Encoding": "gzip;q=0"})
        self.assertNotIn("Content-Encoding", headers)

    def test_gzip_download_csv(self):
        big_csv = HEADER + "\n" + "".join(
            f"{1000 + i},A1,Lantern,1,2026-12-01,5.00,17850,UK\n"
            for i in range(100))
        _, _, plain = post_csv(self.app, "/download/clean", big_csv)
        _, headers, body = post_csv(
            self.app, "/download/clean", big_csv,
            headers={"Accept-Encoding": "gzip"})
        self.assertEqual(headers["Content-Encoding"], "gzip")
        self.assertEqual(gzip.decompress(body), plain)


class RateLimitTests(unittest.TestCase):
    def test_limiter_window_with_injected_clock(self):
        now = [1000.0]
        limiter = RateLimiter(limit=3, window_seconds=60,
                              clock=lambda: now[0])
        self.assertEqual([limiter.retry_after("1.1.1.1") for _ in range(3)],
                         [0, 0, 0])
        self.assertGreater(limiter.retry_after("1.1.1.1"), 0)
        self.assertEqual(limiter.retry_after("2.2.2.2"), 0)  # other IP fine
        now[0] += 61
        self.assertEqual(limiter.retry_after("1.1.1.1"), 0)

    def test_post_rate_limit_is_429_with_retry_after(self):
        app = make_application(RateLimiter(limit=2, window_seconds=60))
        self.assertEqual(post_csv(app)[0], "200 OK")
        self.assertEqual(post_csv(app)[0], "200 OK")
        status, headers, body = post_csv(app)
        self.assertEqual(status, "429 Too Many Requests")
        self.assertIn("Retry-After", headers)
        self.assertIn(b"Too many requests", body)

    def test_forwarded_for_is_not_trusted(self):
        app = make_application(RateLimiter(limit=1, window_seconds=60))
        post_csv(app, headers={"X-Forwarded-For": "9.9.9.9"})
        # A fresh spoofed header from the same peer is still limited.
        status, _, _ = post_csv(app, headers={"X-Forwarded-For": "8.8.8.8"})
        self.assertEqual(status, "429 Too Many Requests")
        # A genuinely different peer is not.
        status, _, _ = post_csv(app, remote_addr="198.51.100.9")
        self.assertEqual(status, "200 OK")

    def test_gets_are_not_rate_limited(self):
        app = make_application(RateLimiter(limit=1, window_seconds=60))
        for _ in range(3):
            self.assertEqual(call(app)[0], "200 OK")


class ServerConfigTests(unittest.TestCase):
    def test_handler_hides_versions_and_times_out(self):
        self.assertEqual(AuditRequestHandler.server_version, "Dukaan")
        self.assertEqual(AuditRequestHandler.sys_version, "")
        self.assertEqual(AuditRequestHandler.timeout, 30)


if __name__ == "__main__":
    unittest.main()
