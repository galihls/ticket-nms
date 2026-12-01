from datetime import timedelta
from io import BytesIO

from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from apps.accounts.models import User
from apps.core.models import ActivityLog
from apps.tickets.models import Company, Ticket


class ExportAndChangeRequestTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.admin = User.objects.create_superuser(
            username="admin_report", email="admin@example.com", password="password123"
        )
        self.client.force_login(self.admin)
        Company.objects.get_or_create(name="ITID")
        Company.objects.get_or_create(name="Mitseri")

    def _make_ticket(self, subject, status, days_ago=0, ticket_type=Ticket.Type.PROBLEM, company="ITID"):
        now = timezone.now()
        opened = now - timedelta(days=days_ago)
        closed = opened + timedelta(hours=1) if status == Ticket.Status.CLOSED else None
        return Ticket.objects.create(
            ticket_type=ticket_type,
            subject=subject,
            description="Test description",
            status=status,
            priority=Ticket.Priority.MEDIUM,
            source=Ticket.Source.CHAT,
            company=company,
            requester_name=self.admin.display_name,
            requester_phone="081234567890",
            created_by=self.admin,
            opened_at=opened,
            closed_at=closed,
        )

    def test_export_always_includes_pending_tickets_regardless_of_date_filter(self):
        old_open = self._make_ticket("Old Open 10d", Ticket.Status.OPEN, days_ago=10)
        old_outstanding = self._make_ticket("Old Outstanding 5d", Ticket.Status.OUTSTANDING, days_ago=5)
        old_closed = self._make_ticket("Old Closed 5d", Ticket.Status.CLOSED, days_ago=5)
        today_closed = self._make_ticket("Today Closed", Ticket.Status.CLOSED, days_ago=0)

        # Download Excel with preset=today (narrow filter)
        resp = self.client.get(reverse("reports:download") + "?preset=today&type=detail")
        self.assertEqual(resp.status_code, 200)

        wb = load_workbook(BytesIO(resp.content))
        ws = wb["Ticket Details"]
        exported_numbers = [ws.cell(row=r, column=1).value for r in range(5, ws.max_row + 1)]

        self.assertIn(old_open.number, exported_numbers)
        self.assertIn(old_outstanding.number, exported_numbers)
        self.assertIn(today_closed.number, exported_numbers)
        self.assertNotIn(old_closed.number, exported_numbers)

        # Also test with shift filter (e.g. shift_1) — pending tickets must still be carried over
        resp_shift = self.client.get(reverse("reports:download") + "?preset=shift_1&type=detail")
        self.assertEqual(resp_shift.status_code, 200)
        wb_shift = load_workbook(BytesIO(resp_shift.content))
        ws_shift = wb_shift["Ticket Details"]
        shift_numbers = [ws_shift.cell(row=r, column=1).value for r in range(5, ws_shift.max_row + 1)]
        self.assertIn(old_open.number, shift_numbers)
        self.assertIn(old_outstanding.number, shift_numbers)
        self.assertNotIn(old_closed.number, shift_numbers)

    def test_export_respects_company_filter_with_pending_carryover(self):
        itid_pending = self._make_ticket("ITID Pending", Ticket.Status.OUTSTANDING, days_ago=7, company="ITID")
        mitseri_pending = self._make_ticket("Mitseri Pending", Ticket.Status.OUTSTANDING, days_ago=7, company="Mitseri")

        resp = self.client.get(reverse("reports:download") + "?preset=today&company=ITID&type=detail")
        self.assertEqual(resp.status_code, 200)
        wb = load_workbook(BytesIO(resp.content))
        ws = wb["Ticket Details"]
        exported_numbers = [ws.cell(row=r, column=1).value for r in range(5, ws.max_row + 1)]

        self.assertIn(itid_pending.number, exported_numbers)
        self.assertNotIn(mitseri_pending.number, exported_numbers)

    def test_change_request_ticket_creation_and_reporting(self):
        # Create CR ticket via form view
        post_resp = self.client.post(reverse("tickets:create"), {
            "ticket_type": Ticket.Type.CHANGE_REQUEST,
            "subject": "Upgrade Firmware Core Switch",
            "description": "Scheduled firmware upgrade window",
            "status": Ticket.Status.OPEN,
            "priority": Ticket.Priority.LOW,
            "source": Ticket.Source.EMAIL,
            "company": "ITID",
            "requester_phone": "081234567890",
        })
        self.assertEqual(post_resp.status_code, 302)

        cr_ticket = Ticket.objects.get(subject="Upgrade Firmware Core Switch")
        self.assertEqual(cr_ticket.ticket_type, "CR")
        self.assertIn("CR", cr_ticket.number)
        self.assertEqual(cr_ticket.get_ticket_type_display(), "Change Request")

        # Verify Dashboard & Export page render cleanly
        self.assertEqual(self.client.get("/").status_code, 200)
        export_page = self.client.get(reverse("reports:export"))
        self.assertEqual(export_page.status_code, 200)
        self.assertContains(export_page, "Change Req")

        # Verify Summary Excel includes CR row with count 1
        rekap_resp = self.client.get(reverse("reports:download") + "?preset=today&type=rekap")
        self.assertEqual(rekap_resp.status_code, 200)
        wb = load_workbook(BytesIO(rekap_resp.content))
        ws = wb["Summary"]
        rows = [[ws.cell(row=r, column=c).value for c in range(1, 4)] for r in range(1, ws.max_row + 1)]
        self.assertIn(["Change Request", "CR", 1], rows)

    def test_export_includes_created_by_updated_by_and_closed_by(self):
        agent_a = User.objects.create_user(
            username="agent_a", first_name="Andi", last_name="Creator", password="pw", is_staff=True
        )
        agent_b = User.objects.create_user(
            username="agent_b", first_name="Budi", last_name="Updater", password="pw", is_staff=True
        )
        agent_c = User.objects.create_user(
            username="agent_c", first_name="Citra", last_name="Closer", password="pw", is_staff=True
        )

        # Agent A creates ticket
        self.client.force_login(agent_a)
        self.client.post(reverse("tickets:create"), {
            "ticket_type": Ticket.Type.PROBLEM,
            "subject": "Router Down",
            "description": "Link down",
            "status": Ticket.Status.OPEN,
            "priority": Ticket.Priority.MEDIUM,
            "source": Ticket.Source.CHAT,
            "company": "ITID",
            "requester_phone": "08123",
            "problem_category": Ticket.ProblemCategory.LOS,
        })
        t = Ticket.objects.get(subject="Router Down")

        # Agent B replies (updates)
        self.client.force_login(agent_b)
        self.client.post(reverse("tickets:reply", args=[t.number]), {"body": "Checking fiber"})
        t.refresh_from_db()
        self.assertEqual(t.updated_by, agent_b)
        self.assertIsNone(t.closed_by)

        # Export while still open -> Created By=Andi Creator, Updated By=Budi Updater, Closed By=—
        resp1 = self.client.get(reverse("reports:download") + "?preset=today&type=detail")
        wb1 = load_workbook(BytesIO(resp1.content))
        ws1 = wb1["Ticket Details"]
        headers = [ws1.cell(row=4, column=c).value for c in range(1, ws1.max_column + 1)]
        self.assertNotIn("Agent", headers)
        self.assertIn("Created By", headers)
        self.assertIn("Updated By", headers)
        self.assertIn("Closed By", headers)

        c_idx = headers.index("Created By") + 1
        u_idx = headers.index("Updated By") + 1
        cl_idx = headers.index("Closed By") + 1
        self.assertEqual(ws1.cell(row=5, column=c_idx).value, "Andi Creator")
        self.assertEqual(ws1.cell(row=5, column=u_idx).value, "Budi Updater")
        self.assertEqual(ws1.cell(row=5, column=cl_idx).value, "—")

        # Agent C closes ticket
        self.client.force_login(agent_c)
        self.client.post(reverse("tickets:close", args=[t.number]), {
            "reason_category": "Resolved",
            "reason": "Fiber spliced",
        })
        t.refresh_from_db()
        self.assertEqual(t.closed_by, agent_c)
        self.assertEqual(t.updated_by, agent_c)

        resp2 = self.client.get(reverse("reports:download") + "?preset=today&type=detail")
        wb2 = load_workbook(BytesIO(resp2.content))
        ws2 = wb2["Ticket Details"]
        self.assertEqual(ws2.cell(row=5, column=c_idx).value, "Andi Creator")
        self.assertEqual(ws2.cell(row=5, column=u_idx).value, "Citra Closer")
        self.assertEqual(ws2.cell(row=5, column=cl_idx).value, "Citra Closer")

    def test_export_falls_back_to_activity_log_for_historical_tickets(self):
        closer = User.objects.create_user(
            username="hist_closer", first_name="Dedi", last_name="Lama", password="pw"
        )
        t = self._make_ticket("Historical Closed", Ticket.Status.CLOSED, days_ago=0)
        # Simulate pre-migration ticket where updated_by and closed_by are NULL
        self.assertIsNone(t.updated_by)
        self.assertIsNone(t.closed_by)
        ActivityLog.record(
            closer, ActivityLog.Verb.TICKET_CLOSE,
            target_label=t.number, subject=t.subject, status="Closed",
        )

        resp = self.client.get(reverse("reports:download") + "?preset=today&type=detail")
        wb = load_workbook(BytesIO(resp.content))
        ws = wb["Ticket Details"]
        headers = [ws.cell(row=4, column=c).value for c in range(1, ws.max_column + 1)]
        u_idx = headers.index("Updated By") + 1
        cl_idx = headers.index("Closed By") + 1
        self.assertEqual(ws.cell(row=5, column=u_idx).value, "Dedi Lama")
        self.assertEqual(ws.cell(row=5, column=cl_idx).value, "Dedi Lama")
