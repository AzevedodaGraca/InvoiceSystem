import os
import sys
import unittest
import uuid
from unittest.mock import patch

# Add project root to python path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from httpx import ASGITransport, AsyncClient

from src.api.router import require_authenticated_user
from src.config import Settings, settings
from src.database.session import async_engine
from src.main import STATIC_DIR, app, create_app
from src.services.auth_service import (
    SESSION_COOKIE_NAME,
    hash_password,
    invalidate_session,
    reset_login_rate_limit,
)
from src.services.pdf_service import OCRError


class TestStage61AuthAndSecurity(unittest.IsolatedAsyncioTestCase):
    """
    Stage 6.1 — Comprehensive Security Hardening & Single-User Authentication Tests.
    Runs with ZERO authentication dependency overrides against the real Argon2id + Redis stack.
    """

    @classmethod
    def setUpClass(cls):
        cls.test_username = "stage61_admin"
        cls.test_password = "Str0ng!TestPassword#2026"
        cls.test_password_hash = hash_password(cls.test_password)
        cls.test_session_secret = "s" * 48  # >= 32 chars

    async def asyncSetUp(self):
        # Ensure real authentication is enforced (no overrides)
        app.dependency_overrides.pop(require_authenticated_user, None)
        self.transport = ASGITransport(app=app)
        self.created_tokens = []

        # Patch settings with valid test credentials & session secret
        self._orig_env = settings.APP_ENV
        self._orig_user = settings.APP_ADMIN_USERNAME
        self._orig_hash = settings.APP_ADMIN_PASSWORD_HASH
        self._orig_secret = settings.SESSION_SECRET_KEY
        self._orig_max_rl = settings.LOGIN_RATE_LIMIT_MAX_ATTEMPTS
        self._orig_win_rl = settings.LOGIN_RATE_LIMIT_WINDOW_SECONDS

        settings.APP_ENV = "development"
        settings.APP_ADMIN_USERNAME = self.test_username
        settings.APP_ADMIN_PASSWORD_HASH = self.test_password_hash
        settings.SESSION_SECRET_KEY = self.test_session_secret
        settings.LOGIN_RATE_LIMIT_MAX_ATTEMPTS = 5
        settings.LOGIN_RATE_LIMIT_WINDOW_SECONDS = 300

        reset_login_rate_limit("127.0.0.1")
        reset_login_rate_limit("unknown")

    async def asyncTearDown(self):
        for token in self.created_tokens:
            invalidate_session(token)
        reset_login_rate_limit("127.0.0.1")
        reset_login_rate_limit("unknown")

        settings.APP_ENV = self._orig_env
        settings.APP_ADMIN_USERNAME = self._orig_user
        settings.APP_ADMIN_PASSWORD_HASH = self._orig_hash
        settings.SESSION_SECRET_KEY = self._orig_secret
        settings.LOGIN_RATE_LIMIT_MAX_ATTEMPTS = self._orig_max_rl
        settings.LOGIN_RATE_LIMIT_WINDOW_SECONDS = self._orig_win_rl

        await async_engine.dispose()

    async def _login_client(self, ac: AsyncClient) -> str:
        resp = await ac.post(
            "/api/v1/auth/login",
            json={"username": self.test_username, "password": self.test_password},
            headers={"Origin": "http://test"},
        )
        self.assertEqual(resp.status_code, 200, f"Login failed: {resp.text}")
        token = resp.cookies.get(SESSION_COOKIE_NAME)
        self.assertIsNotNone(token)
        self.created_tokens.append(token)
        return token

    # -------------------------------------------------------------------------
    # 1. Authentication Lifecycle Tests
    # -------------------------------------------------------------------------

    async def test_01_auth_me_requires_session(self):
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            resp = await ac.get("/api/v1/auth/me")
        self.assertEqual(resp.status_code, 401)

    async def test_02_login_invalid_credentials_rejected_without_enumeration(self):
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            r_bad_user = await ac.post(
                "/api/v1/auth/login",
                json={"username": "nonexistent_user", "password": self.test_password},
            )
            r_bad_pass = await ac.post(
                "/api/v1/auth/login",
                json={"username": self.test_username, "password": "WrongPassword!"},
            )
        self.assertEqual(r_bad_user.status_code, 401)
        self.assertEqual(r_bad_pass.status_code, 401)
        # Same generic error message regardless of whether username or password failed
        self.assertEqual(r_bad_user.json()["detail"], r_bad_pass.json()["detail"])
        self.assertNotIn(SESSION_COOKIE_NAME, r_bad_user.cookies)
        self.assertNotIn(SESSION_COOKIE_NAME, r_bad_pass.cookies)

    async def test_03_login_cookie_attributes_me_and_logout_invalidation(self):
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            login_resp = await ac.post(
                "/api/v1/auth/login",
                json={"username": self.test_username, "password": self.test_password},
                headers={"Origin": "http://test"},
            )
            self.assertEqual(login_resp.status_code, 200)
            body = login_resp.json()
            self.assertTrue(body["authenticated"])
            self.assertEqual(body["username"], self.test_username)
            # Never expose password hash or session token in response body
            self.assertNotIn(self.test_password_hash, login_resp.text)

            set_cookie = login_resp.headers.get("set-cookie", "")
            self.assertIn(f"{SESSION_COOKIE_NAME}=", set_cookie)
            self.assertIn("HttpOnly", set_cookie)
            self.assertIn("SameSite=lax", set_cookie.lower().replace("samesite=lax", "SameSite=lax"))
            self.assertIn("Path=/", set_cookie)
            self.assertIn("Max-Age=", set_cookie)

            session_token = login_resp.cookies.get(SESSION_COOKIE_NAME)
            self.assertIsNotNone(session_token)
            self.assertNotIn(session_token, login_resp.text)
            self.created_tokens.append(session_token)

            # /auth/me succeeds with valid session
            me_resp = await ac.get("/api/v1/auth/me")
            self.assertEqual(me_resp.status_code, 200)
            self.assertTrue(me_resp.json()["authenticated"])

            # Logout invalidates session server-side
            logout_resp = await ac.post("/api/v1/auth/logout", headers={"Origin": "http://test"})
            self.assertEqual(logout_resp.status_code, 200)

            # Previously valid session token CANNOT be reused after logout
            async with AsyncClient(
                transport=self.transport,
                base_url="http://test",
                cookies={SESSION_COOKIE_NAME: session_token},
            ) as ac_reuse:
                reuse_resp = await ac_reuse.get("/api/v1/auth/me")
            self.assertEqual(reuse_resp.status_code, 401)

    async def test_04_login_rate_limiting_blocks_repeated_failures(self):
        settings.LOGIN_RATE_LIMIT_MAX_ATTEMPTS = 3
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            for _ in range(3):
                r = await ac.post(
                    "/api/v1/auth/login",
                    json={"username": self.test_username, "password": "wrong"},
                )
                self.assertEqual(r.status_code, 401)

            blocked = await ac.post(
                "/api/v1/auth/login",
                json={"username": self.test_username, "password": self.test_password},
            )
            self.assertEqual(blocked.status_code, 429)
            self.assertIn("retry-after", blocked.headers)

    # -------------------------------------------------------------------------
    # 2. API Endpoint Protection Tests (All Routes Must Require Auth)
    # -------------------------------------------------------------------------

    async def test_05_all_protected_endpoints_reject_unauthenticated_requests(self):
        fake_id = str(uuid.uuid4())
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            checks = [
                ("GET", "/api/v1/invoices", {}),
                ("GET", f"/api/v1/invoice/{fake_id}", {}),
                ("GET", f"/api/v1/invoice/{fake_id}/pdf", {}),
                ("POST", "/api/v1/upload-invoice", {"files": {"file": ("a.pdf", b"%PDF-1.4", "application/pdf")}}),
                ("DELETE", f"/api/v1/invoice/{fake_id}", {}),
                ("GET", f"/api/v1/jobs/{fake_id}", {}),
                ("POST", f"/api/v1/jobs/{fake_id}/retry", {}),
                ("GET", "/api/v1/dashboard/summary", {}),
                ("POST", "/api/v1/extract-text", {"json": {"filename": "test.pdf"}}),
                ("POST", "/api/v1/parse-invoice", {"json": {"filename": "test.pdf"}}),
            ]
            for method, path, kwargs in checks:
                resp = await ac.request(method, path, **kwargs)
                self.assertEqual(
                    resp.status_code,
                    401,
                    f"Expected 401 for unauthenticated {method} {path}, got {resp.status_code}",
                )

            # recover-stale preserves fail-closed 403 when neither X-Admin-Key nor session is provided
            rec_resp = await ac.post("/api/v1/jobs/recover-stale")
            self.assertEqual(rec_resp.status_code, 403)

    async def test_06_authenticated_requests_succeed_on_protected_endpoints(self):
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            await self._login_client(ac)

            inv_resp = await ac.get("/api/v1/invoices")
            self.assertEqual(inv_resp.status_code, 200)
            self.assertIsInstance(inv_resp.json(), list)

            summary_resp = await ac.get("/api/v1/dashboard/summary")
            self.assertEqual(summary_resp.status_code, 200)
            self.assertIn("total_invoices_count", summary_resp.json())

    # -------------------------------------------------------------------------
    # 3. CORS & CSRF Protection Tests
    # -------------------------------------------------------------------------

    async def test_07_csrf_blocks_untrusted_origin_referer_and_cross_site(self):
        fake_id = str(uuid.uuid4())
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            await self._login_client(ac)

            # Untrusted Origin on DELETE
            r1 = await ac.delete(
                f"/api/v1/invoice/{fake_id}",
                headers={"Origin": "https://evil.example.com"},
            )
            self.assertEqual(r1.status_code, 403)
            self.assertIn("CSRF", r1.json()["detail"])

            # Untrusted Origin on POST login
            r2 = await ac.post(
                "/api/v1/auth/login",
                json={"username": self.test_username, "password": self.test_password},
                headers={"Origin": "https://evil.example.com"},
            )
            self.assertEqual(r2.status_code, 403)

            # Untrusted Referer fallback
            r3 = await ac.post(
                "/api/v1/auth/logout",
                headers={"Referer": "https://evil.example.com/attack.html"},
            )
            self.assertEqual(r3.status_code, 403)

            # Sec-Fetch-Site: cross-site
            r4 = await ac.post(
                "/api/v1/auth/logout",
                headers={"Sec-Fetch-Site": "cross-site"},
            )
            self.assertEqual(r4.status_code, 403)

            # Same-origin request succeeds (404 because fake_id doesn't exist, NOT 403)
            r5 = await ac.delete(
                f"/api/v1/invoice/{fake_id}",
                headers={"Origin": "http://test"},
            )
            self.assertEqual(r5.status_code, 404)

    async def test_08_cors_accepts_trusted_origin_and_rejects_untrusted_and_wildcard(self):
        cfg = Settings(
            APP_ENV="development",
            CORS_ORIGINS="https://trusted.example.com, *",
        )
        # Wildcard '*' must be stripped
        self.assertEqual(cfg.cors_origins_list, ["https://trusted.example.com"])

        cors_app = create_app(cfg)
        transport = ASGITransport(app=cors_app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            ok_preflight = await ac.options(
                "/api/v1/auth/me",
                headers={
                    "Origin": "https://trusted.example.com",
                    "Access-Control-Request-Method": "GET",
                },
            )
            self.assertEqual(
                ok_preflight.headers.get("access-control-allow-origin"),
                "https://trusted.example.com",
            )

            bad_preflight = await ac.options(
                "/api/v1/auth/me",
                headers={
                    "Origin": "https://untrusted.example.com",
                    "Access-Control-Request-Method": "GET",
                },
            )
            self.assertIsNone(bad_preflight.headers.get("access-control-allow-origin"))

    # -------------------------------------------------------------------------
    # 4. Security Headers, Production Mode & Docs Disabling Tests
    # -------------------------------------------------------------------------

    async def test_09_security_headers_and_production_docs_disabled(self):
        # Development headers: no HSTS, docs enabled
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            dev_resp = await ac.get("/")
            self.assertEqual(dev_resp.headers.get("x-content-type-options"), "nosniff")
            self.assertEqual(dev_resp.headers.get("x-frame-options"), "DENY")
            self.assertEqual(dev_resp.headers.get("referrer-policy"), "strict-origin-when-cross-origin")
            self.assertIn("script-src 'self'", dev_resp.headers.get("content-security-policy", ""))
            self.assertIsNone(dev_resp.headers.get("strict-transport-security"))

            dev_docs = await ac.get("/docs")
            self.assertEqual(dev_docs.status_code, 200)

        # Production fail-closed config validation
        incomplete_prod = Settings(
            APP_ENV="production",
            APP_ADMIN_USERNAME="",
            APP_ADMIN_PASSWORD_HASH="",
            SESSION_SECRET_KEY="short",
        )
        with self.assertRaises(RuntimeError):
            incomplete_prod.validate_security_config()

        # Production app: HSTS enabled, /docs /redoc /openapi.json disabled, legacy endpoints disabled
        prod_cfg = Settings(
            APP_ENV="production",
            APP_ADMIN_USERNAME=self.test_username,
            APP_ADMIN_PASSWORD_HASH=self.test_password_hash,
            SESSION_SECRET_KEY=self.test_session_secret,
            CORS_ORIGINS="",
        )
        prod_cfg.validate_security_config()
        prod_app = create_app(prod_cfg)
        prod_transport = ASGITransport(app=prod_app)

        settings.APP_ENV = "production"
        async with AsyncClient(transport=prod_transport, base_url="https://invoices.local") as ac:
            prod_root = await ac.get("/")
            self.assertIn("max-age=31536000", prod_root.headers.get("strict-transport-security", ""))

            self.assertEqual((await ac.get("/docs")).status_code, 404)
            self.assertEqual((await ac.get("/redoc")).status_code, 404)
            self.assertEqual((await ac.get("/openapi.json")).status_code, 404)

            # Login in production sets Secure cookie flag
            login_resp = await ac.post(
                "/api/v1/auth/login",
                json={"username": self.test_username, "password": self.test_password},
                headers={"Origin": "https://invoices.local"},
            )
            self.assertEqual(login_resp.status_code, 200)
            self.assertIn("Secure", login_resp.headers.get("set-cookie", ""))
            tok = login_resp.cookies.get(SESSION_COOKIE_NAME)
            if tok:
                self.created_tokens.append(tok)

            # Legacy endpoints disabled in production even when authenticated
            ext_resp = await ac.post(
                "/api/v1/extract-text",
                json={"filename": "any.pdf"},
                headers={"Origin": "https://invoices.local"},
            )
            parse_resp = await ac.post(
                "/api/v1/parse-invoice",
                json={"filename": "any.pdf"},
                headers={"Origin": "https://invoices.local"},
            )
            self.assertEqual(ext_resp.status_code, 404)
            self.assertEqual(parse_resp.status_code, 404)

    # -------------------------------------------------------------------------
    # 5. Error Sanitization & Frontend Auth/XSS Integrity Tests
    # -------------------------------------------------------------------------

    async def test_10_error_responses_do_not_leak_internal_paths_or_tracebacks(self):
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            await self._login_client(ac)

            with patch(
                "src.api.router.OCRService.extract_invoice_text",
                side_effect=OCRError("Tesseract missing at /usr/local/secret/bin — run brew install tesseract"),
            ):
                resp = await ac.post(
                    "/api/v1/extract-text",
                    json={"filename": "dummy.pdf"},
                    headers={"Origin": "http://test"},
                )

        self.assertEqual(resp.status_code, 500)
        detail = resp.json().get("detail", "")
        self.assertNotIn("/usr/local/secret/bin", detail)
        self.assertNotIn("brew install", detail)

    def test_11_frontend_login_logout_and_dom_xss_fix_integrity(self):
        with open(os.path.join(STATIC_DIR, "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
        self.assertIn('id="login-screen"', html)
        self.assertIn('id="login-form"', html)
        self.assertIn('id="btn-logout"', html)
        self.assertIn('id="app-container" hidden', html)

        with open(os.path.join(STATIC_DIR, "js", "api.js"), "r", encoding="utf-8") as f:
            api_js = f.read()
        self.assertIn("credentials: 'same-origin'", api_js)
        self.assertIn("export async function checkAuth", api_js)
        self.assertIn("export async function login", api_js)
        self.assertIn("export async function logout", api_js)
        self.assertIn("export function setUnauthorizedHandler", api_js)

        with open(os.path.join(STATIC_DIR, "js", "app.js"), "r", encoding="utf-8") as f:
            app_js = f.read()
        self.assertIn("initAuth()", app_js)
        self.assertIn("messageSpan.textContent = String(message ?? '')", app_js)
        # Ensure untrusted ${message} is never interpolated into innerHTML
        self.assertNotIn("<span>${message}</span>", app_js)


if __name__ == "__main__":
    unittest.main()
