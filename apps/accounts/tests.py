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


class AgentScoringAndMergeTests(TestCase):
    def setUp(self):
        from apps.tickets.models import Company
        self.client = Client()
        self.admin = User.objects.create_superuser(
            username="score_admin", email="admin@initech.co.id", password="pw"
        )
        Company.objects.get_or_create(name="ITID")

    def _make_ticket(self, subject, created_by, closed_by=None, status="open",
                     priority="medium", ticket_type="PR", days_open=0):
        from datetime import timedelta
        from django.utils import timezone
        from apps.tickets.models import Ticket

        now = timezone.now()
        opened = now - timedelta(days=days_open)
        closed = now if status == Ticket.Status.CLOSED else None
        return Ticket.objects.create(
            ticket_type=ticket_type,
            subject=subject,
            description="Test",
            status=status,
            priority=priority,
            source=Ticket.Source.CHAT,
            company="ITID",
            requester_name=created_by.display_name,
            requester_phone="08123",
            created_by=created_by,
            closed_by=closed_by,
            opened_at=opened,
            closed_at=closed,
        )

    def test_scoring_formula_and_ranking_for_level_and_aging_high_priority(self):
        from apps.accounts.scoring import compute_agent_scores
        from apps.tickets.models import Ticket

        agent_a = User.objects.create_user(username="agent_a", first_name="Andi", password="pw")
        agent_b = User.objects.create_user(username="agent_b", first_name="Budi", password="pw")
        agent_c = User.objects.create_user(username="agent_c", first_name="Citra", password="pw")

        # Agent A: creates 2 (+2) and closes 1 normal (+1) => 3 pts
        self._make_ticket("T1", created_by=agent_a, closed_by=agent_a, status=Ticket.Status.CLOSED, priority="low", days_open=1)
        self._make_ticket("T2", created_by=agent_a, status=Ticket.Status.OPEN, priority="medium", days_open=0)

        # Agent B: closes 1 Level High (+3) + closes 1 Medium aged 6 days (+3) => 6 pts
        self._make_ticket("T3", created_by=self.admin, closed_by=agent_b, status=Ticket.Status.CLOSED, priority="high", days_open=0)
        self._make_ticket("T4", created_by=self.admin, closed_by=agent_b, status=Ticket.Status.CLOSED, priority="medium", days_open=6)

        # Agent C: closes 1 RC aged 65 days (+3) + closes 1 RC aged 10 days (+1) => 4 pts
        self._make_ticket("T5", created_by=self.admin, closed_by=agent_c, status=Ticket.Status.CLOSED, priority="medium", ticket_type="RC", days_open=65)
        self._make_ticket("T6", created_by=self.admin, closed_by=agent_c, status=Ticket.Status.CLOSED, priority="medium", ticket_type="RC", days_open=10)

        agents, top_agents, summary = compute_agent_scores()
        by_name = {a["name"]: a for a in agents}

        self.assertEqual(by_name["Budi"]["points"], 6)
        self.assertEqual(by_name["Budi"]["closed_high"], 2)
        self.assertEqual(by_name["Citra"]["points"], 4)
        self.assertEqual(by_name["Citra"]["closed_high"], 1)
        self.assertEqual(by_name["Citra"]["closed_normal"], 1)
        self.assertEqual(by_name["Andi"]["points"], 3)
        self.assertEqual(by_name["Andi"]["created"], 2)
        self.assertEqual(by_name["Andi"]["closed_normal"], 1)

        # Verify leaderboard order (Top 3: Budi 6, Citra 4, score_admin 4 [created 4], Andi 3)
        self.assertEqual(top_agents[0]["name"], "Budi")
        self.assertEqual(top_agents[0]["rank"], 1)

        # Verify /akun/agent/ page & Agent Performance Excel export & /tiket/?agent=
        self.client.force_login(self.admin)
        page = self.client.get(reverse("accounts:agents"))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Top Agent Leaderboard")
        self.assertContains(page, "Budi")

        # Regular (non-admin) user does NOT see Top 3 Agents on Dashboard
        self.client.force_login(agent_a)
        dash_user = self.client.get("/")
        self.assertEqual(dash_user.status_code, 200)
        self.assertNotContains(dash_user, "Top 3 Agents")
        self.assertEqual(dash_user.context["top_agents"], [])

        # Staff admin (is_staff=True) DOES see Top 3 Agents on Dashboard
        staff_admin = User.objects.create_user(username="staff_admin", is_staff=True, password="pw")
        self.client.force_login(staff_admin)
        dash_staff = self.client.get("/")
        self.assertEqual(dash_staff.status_code, 200)
        self.assertContains(dash_staff, "Top 3 Agents")
        self.assertContains(dash_staff, "Full Leaderboard")
        self.assertEqual(len(dash_staff.context["top_agents"]), 3)

        # Superuser DOES see Top 3 Agents on Dashboard
        self.client.force_login(self.admin)
        dash_super = self.client.get("/")
        self.assertEqual(dash_super.status_code, 200)
        self.assertContains(dash_super, "Top 3 Agents")
        self.assertEqual(len(dash_super.context["top_agents"]), 3)

        filtered_tickets = self.client.get(reverse("tickets:list") + f"?agent={agent_b.id}")
        self.assertEqual(filtered_tickets.status_code, 200)
        self.assertContains(filtered_tickets, "T3")
        self.assertContains(filtered_tickets, "T4")

        from io import BytesIO
        from openpyxl import load_workbook
        xl_resp = self.client.get(reverse("reports:download") + "?preset=30d&type=agent")
        self.assertEqual(xl_resp.status_code, 200)
        wb = load_workbook(BytesIO(xl_resp.content))
        ws = wb["Agent Performance"]
        headers = [ws.cell(row=4, column=c).value for c in range(1, ws.max_column + 1)]
        self.assertIn("Total Points", headers)
        self.assertIn("Closed High (+3)", headers)

    def test_historical_activity_log_fallback_counts_points(self):
        from apps.accounts.scoring import compute_agent_scores
        from apps.tickets.models import Ticket

        legacy_closer = User.objects.create_user(username="legacy_agent", first_name="Dedi", password="pw")
        t = self._make_ticket(
            "Legacy High", created_by=self.admin, closed_by=None,
            status=Ticket.Status.CLOSED, priority="high", days_open=1,
        )
        ActivityLog.record(
            legacy_closer, ActivityLog.Verb.TICKET_CLOSE,
            target_label=t.number, subject=t.subject, status="Closed",
        )

        agents, _top, _summary = compute_agent_scores()
        by_name = {a["name"]: a for a in agents}
        self.assertEqual(by_name["Dedi"]["closed_high"], 1)
        self.assertEqual(by_name["Dedi"]["points"], 3)

    def test_merge_user_command_transfers_all_tickets_and_points_to_sso_account(self):
        from io import StringIO
        from django.core.management import call_command
        from apps.accounts.scoring import compute_agent_scores
        from apps.tickets.models import Ticket

        old_local = User.objects.create_user(username="angga_lokal", first_name="Angga", is_staff=True, password="pw")
        new_sso = User.objects.create_user(username="agalih", email="agalih@initech.co.id", first_name="Galih")

        self._make_ticket("Old T1", created_by=old_local, closed_by=old_local, status=Ticket.Status.CLOSED, priority="high")

        # Dry-run should not change anything
        out = StringIO()
        call_command("merge_user", "angga_lokal", "agalih", "--dry-run", stdout=out)
        old_local.refresh_from_db()
        self.assertTrue(old_local.is_active)

        # Real merge transfers ticket + points + admin staff flag and deactivates old user
        call_command("merge_user", "angga_lokal", "agalih", stdout=out)
        old_local.refresh_from_db()
        new_sso.refresh_from_db()
        self.assertFalse(old_local.is_active)
        self.assertTrue(new_sso.is_staff)

        agents, _top, _summary = compute_agent_scores()
        by_user = {a["id"]: a for a in agents}
        self.assertNotIn(old_local.id, by_user)
        self.assertEqual(by_user[new_sso.id]["created"], 1)
        self.assertEqual(by_user[new_sso.id]["closed_high"], 1)
        self.assertEqual(by_user[new_sso.id]["points"], 4)
