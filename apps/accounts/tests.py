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


def _mock_response(status_code, payload):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload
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

    def test_sso_login_redirects_to_entra_id_with_pkce_and_https_redirect_uri(self):
        resp = self.client.get(self.sso_login_url + "?next=/tiket/")
        self.assertEqual(resp.status_code, 302)

        parsed = urlparse(resp["Location"])
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.netloc, "login.microsoftonline.com")
        self.assertEqual(parsed.path, "/test-tenant-id-123/oauth2/v2.0/authorize")

        qs = parse_qs(parsed.query)
        self.assertEqual(qs["client_id"], ["test-client-id-456"])
        self.assertEqual(qs["response_type"], ["code"])
        self.assertEqual(qs["code_challenge_method"], ["S256"])
        self.assertEqual(
            qs["redirect_uri"],
            ["https://ticket.initech.co.id/akun/masuk/sso/callback/"],
        )
        self.assertEqual(qs["state"][0], self.client.session["sso_state"])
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

    @patch("apps.accounts.sso.requests.get")
    @patch("apps.accounts.sso.requests.post")
    def test_sso_callback_auto_creates_regular_agent_and_logs_in(self, mock_post, mock_get):
        mock_post.return_value = _mock_response(200, {"access_token": "ms-access-token"})
        mock_get.return_value = _mock_response(200, {
            "mail": "Budi.Santoso@initech.co.id",
            "givenName": "Budi",
            "surname": "Santoso",
            "jobTitle": "Network Engineer",
            "department": "NOC",
            "mobilePhone": "081234567890",
        })

        start = self.client.get(self.sso_login_url + "?next=/tiket/")
        state = parse_qs(urlparse(start["Location"]).query)["state"][0]

        resp = self.client.get(f"{self.sso_callback_url}?code=auth-code-1&state={state}")
        self.assertRedirects(resp, "/tiket/")

        user = User.objects.get(email="budi.santoso@initech.co.id")
        self.assertEqual(user.username, "budi.santoso")
        self.assertEqual(user.first_name, "Budi")
        self.assertEqual(user.last_name, "Santoso")
        self.assertEqual(user.position, "Network Engineer")
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)
        self.assertFalse(user.has_usable_password())
        self.assertTrue(ActivityLog.objects.filter(actor=user, verb=ActivityLog.Verb.LOGIN).exists())

    @patch("apps.accounts.sso.requests.get")
    @patch("apps.accounts.sso.requests.post")
    def test_sso_callback_links_existing_user_and_preserves_admin_role(self, mock_post, mock_get):
        existing = User.objects.create_superuser(
            username="angga",
            email="angga@initech.co.id",
            password="LocalPassword!123",
        )
        mock_post.return_value = _mock_response(200, {"access_token": "ms-access-token"})
        mock_get.return_value = _mock_response(200, {
            "userPrincipalName": "ANGGA@initech.co.id",
            "displayName": "Galih Angga",
        })

        start = self.client.get(self.sso_login_url)
        state = parse_qs(urlparse(start["Location"]).query)["state"][0]

        resp = self.client.get(f"{self.sso_callback_url}?code=auth-code-2&state={state}")
        self.assertRedirects(resp, reverse("core:dashboard"))

        existing.refresh_from_db()
        self.assertEqual(User.objects.count(), 1)
        self.assertTrue(existing.is_superuser)
        self.assertTrue(existing.is_staff)
        self.assertEqual(existing.first_name, "Galih")
        self.assertEqual(existing.last_name, "Angga")
        self.assertEqual(int(self.client.session["_auth_user_id"]), existing.pk)

    @patch("apps.accounts.sso.requests.get")
    @patch("apps.accounts.sso.requests.post")
    def test_sso_callback_blocks_external_domain(self, mock_post, mock_get):
        mock_post.return_value = _mock_response(200, {"access_token": "ms-access-token"})
        mock_get.return_value = _mock_response(200, {
            "mail": "outsider@gmail.com",
            "displayName": "Outsider",
        })

        start = self.client.get(self.sso_login_url)
        state = parse_qs(urlparse(start["Location"]).query)["state"][0]

        resp = self.client.get(f"{self.sso_callback_url}?code=auth-code-3&state={state}", follow=True)
        self.assertRedirects(resp, self.login_url)
        self.assertContains(resp, "Only @initech.co.id Microsoft accounts")
        self.assertFalse(User.objects.filter(email="outsider@gmail.com").exists())

    @patch("apps.accounts.sso.requests.get")
    @patch("apps.accounts.sso.requests.post")
    def test_sso_callback_blocks_deactivated_user(self, mock_post, mock_get):
        User.objects.create_user(
            username="inactive_staff",
            email="inactive@initech.co.id",
            is_active=False,
        )
        mock_post.return_value = _mock_response(200, {"access_token": "ms-access-token"})
        mock_get.return_value = _mock_response(200, {"mail": "inactive@initech.co.id"})

        start = self.client.get(self.sso_login_url)
        state = parse_qs(urlparse(start["Location"]).query)["state"][0]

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
