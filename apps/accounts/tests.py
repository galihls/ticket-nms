import base64
import json
import time
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

from django.test import Client, TestCase, override_settings
from django.urls import reverse

from apps.accounts.models import User
from apps.core.models import ActivityLog


SSO_TEST_SETTINGS = {
    "SSO": {
        "ENABLED": True,
        "PROVIDER": "Microsoft 365",
        "PROTOCOL": "OIDC",
        "TENANT_DOMAIN": "initech.co.id",
        "AUTO_CREATE_USER": True,
        "DEMO_MODE": False,
        "DEMO_USERNAME": "rizky.pratama",
    },
    "SSO_TENANT_ID": "test-tenant-id-123",
    "SSO_CLIENT_ID": "test-client-id-456",
    "SSO_CLIENT_SECRET": "test-client-secret-789",
    "SSO_REDIRECT_URI": "",
    "SITE_BASE_URL": "https://ticket.initech.co.id",
}


def _make_id_token(claims):
    header = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()).rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"{header}.{payload}.signature"


def _mock_token_response(status_code, claims=None, extra=None):
    resp = MagicMock()
    resp.status_code = status_code
    body = {}
    if claims is not None:
        base_claims = {
            "iss": "https://login.microsoftonline.com/test-tenant-id-123/v2.0",
            "aud": "test-client-id-456",
            "tid": "test-tenant-id-123",
            "exp": int(time.time()) + 3600,
        }
        base_claims.update(claims)
        body["id_token"] = _make_id_token(base_claims)
    if extra:
        body.update(extra)
    resp.json.return_value = body
    return resp


@override_settings(**SSO_TEST_SETTINGS)
class MicrosoftSSOTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.login_url = reverse("accounts:login")
        self.sso_login_url = reverse("accounts:sso_login")
        self.sso_callback_url = reverse("accounts:sso_callback")

    def test_login_page_shows_both_local_form_and_microsoft_button(self):
        resp = self.client.get(self.login_url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Sign in with Microsoft 365")
        self.assertContains(resp, 'name="username"')
        self.assertNotContains(resp, "test-client-secret-789")

    def test_sso_login_redirects_to_entra_id_with_pure_oidc_scope_and_pkce(self):
        resp = self.client.get(self.sso_login_url + "?next=/tiket/")
        self.assertEqual(resp.status_code, 302)

        parsed = urlparse(resp["Location"])
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.netloc, "login.microsoftonline.com")
        self.assertEqual(parsed.path, "/test-tenant-id-123/oauth2/v2.0/authorize")

        qs = parse_qs(parsed.query)
        self.assertEqual(qs["client_id"], ["test-client-id-456"])
        self.assertEqual(qs["scope"], ["openid profile email"])
        self.assertEqual(qs["code_challenge_method"], ["S256"])
        self.assertEqual(
            qs["redirect_uri"],
            ["https://ticket.initech.co.id/akun/masuk/sso/callback/"],
        )
        self.assertEqual(qs["state"][0], self.client.session["sso_state"])
        self.assertEqual(qs["nonce"][0], self.client.session["sso_nonce"])
        self.assertTrue(self.client.session["sso_code_verifier"])
        self.assertEqual(self.client.session["sso_next"], "/tiket/")

    def test_sso_callback_rejects_mismatched_state(self):
        self.client.get(self.sso_login_url)
        resp = self.client.get(self.sso_callback_url + "?code=abc&state=wrong-state", follow=True)
        self.assertRedirects(resp, self.login_url)
        self.assertContains(resp, "Invalid or expired Microsoft sign-in session")
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_sso_callback_handles_user_cancellation(self):
        self.client.get(self.sso_login_url)
        resp = self.client.get(self.sso_callback_url + "?error=access_denied", follow=True)
        self.assertRedirects(resp, self.login_url)
        self.assertContains(resp, "Microsoft 365 sign-in was cancelled")
        self.assertNotIn("_auth_user_id", self.client.session)

    @patch("apps.accounts.sso.requests.post")
    def test_sso_callback_auto_creates_regular_agent_from_id_token(self, mock_post):
        start = self.client.get(self.sso_login_url + "?next=/tiket/")
        qs = parse_qs(urlparse(start["Location"]).query)
        state, nonce = qs["state"][0], qs["nonce"][0]

        mock_post.return_value = _mock_token_response(200, {
            "nonce": nonce,
            "email": "Budi.Santoso@initech.co.id",
            "given_name": "Budi",
            "family_name": "Santoso",
        })

        resp = self.client.get(f"{self.sso_callback_url}?code=auth-code-1&state={state}")
        self.assertRedirects(resp, "/tiket/")

        user = User.objects.get(email="budi.santoso@initech.co.id")
        self.assertEqual(user.username, "budi.santoso")
        self.assertEqual(user.first_name, "Budi")
        self.assertEqual(user.last_name, "Santoso")
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)
        self.assertFalse(user.has_usable_password())
        self.assertTrue(ActivityLog.objects.filter(actor=user, verb=ActivityLog.Verb.LOGIN).exists())

    @patch("apps.accounts.sso.requests.post")
    def test_sso_callback_links_existing_user_and_preserves_admin_role(self, mock_post):
        existing = User.objects.create_superuser(
            username="angga",
            email="angga@initech.co.id",
            password="LocalPassword!123",
        )
        start = self.client.get(self.sso_login_url)
        qs = parse_qs(urlparse(start["Location"]).query)
        state, nonce = qs["state"][0], qs["nonce"][0]

        mock_post.return_value = _mock_token_response(200, {
            "nonce": nonce,
            "preferred_username": "ANGGA@initech.co.id",
            "name": "Galih Angga",
        })

        resp = self.client.get(f"{self.sso_callback_url}?code=auth-code-2&state={state}")
        self.assertRedirects(resp, reverse("core:dashboard"))

        existing.refresh_from_db()
        self.assertEqual(User.objects.count(), 1)
        self.assertTrue(existing.is_superuser)
        self.assertTrue(existing.is_staff)
        self.assertEqual(existing.first_name, "Galih")
        self.assertEqual(existing.last_name, "Angga")
        self.assertEqual(int(self.client.session["_auth_user_id"]), existing.pk)

    @patch("apps.accounts.sso.requests.post")
    def test_sso_callback_rejects_mismatched_nonce(self, mock_post):
        start = self.client.get(self.sso_login_url)
        state = parse_qs(urlparse(start["Location"]).query)["state"][0]

        mock_post.return_value = _mock_token_response(200, {
            "nonce": "wrong-nonce",
            "preferred_username": "angga@initech.co.id",
        })

        resp = self.client.get(f"{self.sso_callback_url}?code=auth-code-bad&state={state}", follow=True)
        self.assertRedirects(resp, self.login_url)
        self.assertContains(resp, "nonce mismatch")
        self.assertNotIn("_auth_user_id", self.client.session)

    @patch("apps.accounts.sso.requests.post")
    def test_sso_callback_blocks_external_domain(self, mock_post):
        start = self.client.get(self.sso_login_url)
        qs = parse_qs(urlparse(start["Location"]).query)
        state, nonce = qs["state"][0], qs["nonce"][0]

        mock_post.return_value = _mock_token_response(200, {
            "nonce": nonce,
            "email": "outsider@gmail.com",
            "name": "Outsider",
        })

        resp = self.client.get(f"{self.sso_callback_url}?code=auth-code-3&state={state}", follow=True)
        self.assertRedirects(resp, self.login_url)
        self.assertContains(resp, "Only @initech.co.id Microsoft accounts")
        self.assertFalse(User.objects.filter(email="outsider@gmail.com").exists())

    @patch("apps.accounts.sso.requests.post")
    def test_sso_callback_blocks_deactivated_user(self, mock_post):
        User.objects.create_user(
            username="inactive_staff",
            email="inactive@initech.co.id",
            is_active=False,
        )
        start = self.client.get(self.sso_login_url)
        qs = parse_qs(urlparse(start["Location"]).query)
        state, nonce = qs["state"][0], qs["nonce"][0]

        mock_post.return_value = _mock_token_response(200, {
            "nonce": nonce,
            "preferred_username": "inactive@initech.co.id",
        })

        resp = self.client.get(f"{self.sso_callback_url}?code=auth-code-4&state={state}", follow=True)
        self.assertRedirects(resp, self.login_url)
        self.assertContains(resp, "deactivated")
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_local_account_dual_login_still_works_with_sso_enabled(self):
        user = User.objects.create_user(
            username="local_non_initech",
            email="partner@gmail.com",
            password="LocalPassword!123",
        )
        resp = self.client.post(
            self.login_url,
            {"username": "local_non_initech", "password": "LocalPassword!123"},
        )
        self.assertRedirects(resp, reverse("core:dashboard"))
        self.assertEqual(int(self.client.session["_auth_user_id"]), user.pk)

    @override_settings(SSO={**SSO_TEST_SETTINGS["SSO"], "ENABLED": False})
    def test_sso_disabled_hides_button_and_blocks_endpoint(self):
        page = self.client.get(self.login_url)
        self.assertNotContains(page, "Sign in with Microsoft 365")
        resp = self.client.get(self.sso_login_url, follow=True)
        self.assertRedirects(resp, self.login_url)
        self.assertContains(resp, "currently disabled")
