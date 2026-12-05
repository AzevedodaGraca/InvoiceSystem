#!/usr/bin/env python3
"""
=============================================================================
InvoiceSystem — Post-Deployment HTTPS Smoke Test (Stage 6.5B)
=============================================================================
Runs safe, non-destructive end-to-end checks against a deployed InvoiceSystem:
  1. GET /health (200 + security headers)
  2. GET /ready (200, status == "ready")
  3. Unauthenticated GET /api/v1/invoices -> 401
  4. POST /api/v1/auth/login -> 200 (with CSRF Origin header)
  5. Authenticated GET /api/v1/auth/me -> 200
  6. Authenticated GET /api/v1/dashboard/summary -> 200
  7. POST /api/v1/auth/logout -> 200
  8. Post-logout GET /api/v1/auth/me -> 401 (session invalidated)

Usage:
  SMOKE_TEST_USERNAME=admin SMOKE_TEST_PASSWORD=... \
    .venv/bin/python scripts/smoke_test.py --url https://invoices.yourdomain.com

Security guarantees:
  - Never prints passwords, session cookies, or tokens.
  - Always enforces TLS certificate verification (never disables SSL verify).
  - Does not upload, create, modify, or delete any invoice or job records.
=============================================================================
"""

import argparse
import getpass
import http.cookiejar
import json
import os
import ssl
import sys
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse


def _normalize_base_url(raw_url: str, allow_http: bool = False) -> Tuple[str, str]:
    parsed = urlparse((raw_url or "").strip())
    if parsed.scheme not in ("https", "http") or not parsed.netloc:
        raise ValueError("Target URL must include scheme and host (e.g. https://invoices.yourdomain.com).")
    if parsed.scheme != "https" and not allow_http:
        raise ValueError("Refusing non-HTTPS URL by default. Use https:// or pass --allow-http for local testing.")
    base_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path.rstrip('/')}"
    origin = f"{parsed.scheme}://{parsed.netloc}"
    return base_url, origin


def _http_request(
    opener: urllib.request.OpenerDirector,
    method: str,
    url: str,
    headers: Optional[Dict[str, str]] = None,
    json_body: Optional[Dict[str, Any]] = None,
    timeout: float = 10.0,
) -> Tuple[int, Dict[str, str], Optional[Dict[str, Any]]]:
    """Execute HTTP request returning (status_code, lowercased_headers, parsed_json_or_none)."""
    req_headers = {"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"}
    if headers:
        req_headers.update(headers)

    data = None
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        req_headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=req_headers, method=method.upper())
    try:
        with opener.open(req, timeout=timeout) as resp:
            status_code = getattr(resp, "status", 200)
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as err:
        status_code = err.code
        resp_headers = {k.lower(): v for k, v in err.headers.items()}
        raw = err.read().decode("utf-8", errors="replace")

    parsed_json = None
    if raw:
        try:
            parsed_json = json.loads(raw)
        except json.JSONDecodeError:
            parsed_json = None
    return status_code, resp_headers, parsed_json


def run_smoke_test(
    target_url: str,
    username: str,
    password: str,
    allow_http: bool = False,
    timeout: float = 10.0,
    opener: Optional[urllib.request.OpenerDirector] = None,
) -> Tuple[bool, List[str]]:
    """
    Execute the complete post-deployment smoke test.
    Returns (passed, log_lines). Never includes passwords or cookies in log_lines.
    """
    logs: List[str] = []
    try:
        base_url, origin = _normalize_base_url(target_url, allow_http=allow_http)
    except ValueError as exc:
        return False, [f"[FAIL] {exc}"]

    if not username or not password:
        return False, ["[FAIL] Administrator username and password are required."]

    is_https = base_url.startswith("https://")
    if opener is None:
        jar = http.cookiejar.CookieJar()
        # Strict default TLS verification context (never disables certificate verification)
        ssl_ctx = ssl.create_default_context()
        opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=ssl_ctx),
            urllib.request.HTTPCookieProcessor(jar),
        )

    try:
        # 1. /health + Security Headers
        code, hdrs, body = _http_request(opener, "GET", f"{base_url}/health", timeout=timeout)
        if code != 200 or not body or body.get("status") != "ok":
            return False, logs + [f"[FAIL] GET /health returned HTTP {code} (expected 200 status=ok)."]
        logs.append("[OK] GET /health -> 200 (status=ok)")

        # Check security headers
        expected_headers = {
            "x-content-type-options": "nosniff",
            "x-frame-options": "deny",
            "referrer-policy": "strict-origin-when-cross-origin",
        }
        for h_name, h_expected in expected_headers.items():
            actual = (hdrs.get(h_name) or "").lower()
            if h_expected not in actual:
                return False, logs + [f"[FAIL] Missing or unexpected security header '{h_name}'."]
        if "content-security-policy" not in hdrs:
            return False, logs + ["[FAIL] Missing Content-Security-Policy header."]
        if is_https and "strict-transport-security" not in hdrs:
            return False, logs + ["[FAIL] Missing Strict-Transport-Security header on HTTPS deployment."]
        logs.append("[OK] Security headers verified (nosniff, DENY, Referrer-Policy, CSP" + (", HSTS" if is_https else "") + ")")

        # 2. /ready
        code, _, body = _http_request(opener, "GET", f"{base_url}/ready", timeout=timeout)
        if code != 200 or not body or body.get("status") != "ready":
            return False, logs + [f"[FAIL] GET /ready returned HTTP {code} (expected 200 status=ready)."]
        logs.append("[OK] GET /ready -> 200 (database, redis, storage ok)")

        # 3. Unauthenticated GET /api/v1/invoices must be rejected (401)
        code, _, _ = _http_request(opener, "GET", f"{base_url}/api/v1/invoices", timeout=timeout)
        if code != 401:
            return False, logs + [f"[FAIL] Unauthenticated GET /api/v1/invoices returned HTTP {code} (expected 401)."]
        logs.append("[OK] Unauthenticated GET /api/v1/invoices -> 401 Unauthorized")

        # 4. Administrator login
        code, _, body = _http_request(
            opener,
            "POST",
            f"{base_url}/api/v1/auth/login",
            headers={"Origin": origin},
            json_body={"username": username, "password": password},
            timeout=timeout,
        )
        if code != 200 or not body or not body.get("authenticated"):
            return False, logs + [f"[FAIL] POST /api/v1/auth/login returned HTTP {code} (expected 200)."]
        logs.append("[OK] POST /api/v1/auth/login -> 200 (session established)")

        # 5. Authenticated GET /api/v1/auth/me
        code, _, body = _http_request(opener, "GET", f"{base_url}/api/v1/auth/me", timeout=timeout)
        if code != 200 or not body or not body.get("authenticated"):
            return False, logs + [f"[FAIL] Authenticated GET /api/v1/auth/me returned HTTP {code} (expected 200)."]
        logs.append("[OK] Authenticated GET /api/v1/auth/me -> 200")

        # 6. Authenticated GET /api/v1/dashboard/summary
        code, _, body = _http_request(opener, "GET", f"{base_url}/api/v1/dashboard/summary", timeout=timeout)
        if code != 200 or not body or "total_invoices_count" not in body:
            return False, logs + [f"[FAIL] GET /api/v1/dashboard/summary returned HTTP {code} (expected 200)."]
        logs.append(f"[OK] GET /api/v1/dashboard/summary -> 200 (invoices={body['total_invoices_count']})")

        # 7. POST /api/v1/auth/logout
        code, _, _ = _http_request(
            opener,
            "POST",
            f"{base_url}/api/v1/auth/logout",
            headers={"Origin": origin},
            timeout=timeout,
        )
        if code != 200:
            return False, logs + [f"[FAIL] POST /api/v1/auth/logout returned HTTP {code} (expected 200)."]
        logs.append("[OK] POST /api/v1/auth/logout -> 200")

        # 8. Post-logout access must fail with 401
        code, _, _ = _http_request(opener, "GET", f"{base_url}/api/v1/auth/me", timeout=timeout)
        if code != 401:
            return False, logs + [f"[FAIL] Post-logout GET /api/v1/auth/me returned HTTP {code} (expected 401)."]
        logs.append("[OK] Post-logout GET /api/v1/auth/me -> 401 Unauthorized (session invalidated)")

        return True, logs

    except ssl.SSLError as exc:
        return False, logs + [f"[FAIL] TLS certificate verification error: {exc}"]
    except urllib.error.URLError as exc:
        return False, logs + [f"[FAIL] Network connection error: {exc.reason}"]
    except TimeoutError:
        return False, logs + [f"[FAIL] Request timed out after {timeout}s."]
    except Exception as exc:
        return False, logs + [f"[FAIL] Unexpected smoke-test error ({type(exc).__name__})."]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="smoke_test.py",
        description="InvoiceSystem Post-Deployment HTTPS Smoke Test",
    )
    parser.add_argument("--url", required=True, help="Target HTTPS base URL (e.g. https://invoices.yourdomain.com).")
    parser.add_argument("--allow-http", action="store_true", help="Allow plain http:// (local testing only).")
    parser.add_argument("--timeout", type=float, default=10.0, help="Per-request timeout in seconds (default: 10).")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    username = (os.environ.get("SMOKE_TEST_USERNAME") or "").strip()
    password = os.environ.get("SMOKE_TEST_PASSWORD") or ""

    if not username:
        username = input("Admin username: ").strip()
    if not password:
        password = getpass.getpass("Admin password: ")

    ok, logs = run_smoke_test(
        target_url=args.url,
        username=username,
        password=password,
        allow_http=args.allow_http,
        timeout=args.timeout,
    )
    for line in logs:
        print(line, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
