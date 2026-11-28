"""Security response headers (platform#37) — CSP, Permissions-Policy, X-Frame-Options,
nosniff, referrer-policy present on responses (surfaced by the #32 DAST scan)."""

from django.test import TestCase


class SecurityHeadersTests(TestCase):
    def test_headers_present_on_landing(self):
        resp = self.client.get("/")
        self.assertEqual(resp["X-Frame-Options"], "DENY")
        self.assertEqual(resp["X-Content-Type-Options"], "nosniff")
        self.assertEqual(resp["Referrer-Policy"], "strict-origin-when-cross-origin")
        self.assertIn("default-src 'self'", resp["Content-Security-Policy"])
        self.assertIn("frame-ancestors 'none'", resp["Content-Security-Policy"])
        self.assertIn("camera=()", resp["Permissions-Policy"])

    def test_csp_is_self_only(self):
        # #75: compiled CSS and vendored scripts, so no CDN is allowed; Alpine still needs unsafe-eval.
        csp = self.client.get("/")["Content-Security-Policy"]
        self.assertNotIn("cdn.tailwindcss.com", csp)
        self.assertNotIn("unpkg.com", csp)
        self.assertIn("script-src 'self' 'unsafe-eval';", csp)
