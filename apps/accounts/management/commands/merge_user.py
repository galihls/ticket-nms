"""Pindahkan seluruh histori tiket, balasan, artikel, dan log dari akun lama ke akun SSO."""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.accounts.models import User
from apps.core.models import ActivityLog, Notification
from apps.reports.models import ReportExport
from apps.solutions.models import Article
from apps.tickets.models import Ticket, TicketReply


class Command(BaseCommand):
    help = "Gabungkan (merge) seluruh data histori dari akun lokal lama ke akun tujuan (mis. akun SSO)."

    def add_arguments(self, parser):
        parser.add_argument("source_username", help="Username akun lama yang datanya akan dipindahkan.")
        parser.add_argument("target_username", help="Username akun tujuan (mis. akun SSO).")
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Simulasikan jumlah data yang akan dipindahkan tanpa mengubah database.",
        )

    def handle(self, *args, **options):
        src_name = options["source_username"].strip()
        dst_name = options["target_username"].strip()
        dry_run = options["dry_run"]

        if src_name == dst_name:
            raise CommandError("Source dan target username tidak boleh sama.")

        src = User.objects.filter(username=src_name).first()
        if src is None:
            raise CommandError(f"Akun sumber '{src_name}' tidak ditemukan.")

        dst = User.objects.filter(username=dst_name).first()
        if dst is None:
            raise CommandError(f"Akun tujuan '{dst_name}' tidak ditemukan.")

        counts = {
            "tickets_created": Ticket.objects.filter(created_by=src).count(),
            "tickets_updated": Ticket.objects.filter(updated_by=src).count(),
            "tickets_closed": Ticket.objects.filter(closed_by=src).count(),
            "tickets_assigned": Ticket.objects.filter(assignee=src).count(),
            "ticket_replies": TicketReply.objects.filter(author=src).count(),
            "activity_logs": ActivityLog.objects.filter(actor=src).count(),
            "notifications": Notification.objects.filter(actor=src).count(),
            "articles": Article.objects.filter(author=src).count(),
            "report_exports": ReportExport.objects.filter(created_by=src).count(),
        }

        self.stdout.write(
            f"Rencana merge: '{src.username}' ({src.display_name}) -> '{dst.username}' ({dst.display_name})"
        )
        for label, num in counts.items():
            self.stdout.write(f"  - {label}: {num}")

        if dry_run:
            self.stdout.write(self.style.WARNING("[DRY-RUN] Tidak ada perubahan yang disimpan."))
            return

        with transaction.atomic():
            Ticket.objects.filter(created_by=src).update(created_by=dst)
            Ticket.objects.filter(updated_by=src).update(updated_by=dst)
            Ticket.objects.filter(closed_by=src).update(closed_by=dst)
            Ticket.objects.filter(assignee=src).update(assignee=dst)
            TicketReply.objects.filter(author=src).update(author=dst, author_label=dst.display_name)
            ActivityLog.objects.filter(actor=src).update(actor=dst, actor_label=dst.display_name)
            Notification.objects.filter(actor=src).update(actor=dst)
            Article.objects.filter(author=src).update(author=dst)
            ReportExport.objects.filter(created_by=src).update(created_by=dst)

            # Wariskan hak akses admin jika akun lama adalah staff/superuser
            dst_fields = []
            if src.is_staff and not dst.is_staff:
                dst.is_staff = True
                dst_fields.append("is_staff")
            if src.is_superuser and not dst.is_superuser:
                dst.is_superuser = True
                dst_fields.append("is_superuser")
            if dst_fields:
                dst.save(update_fields=dst_fields)

            src.is_active = False
            src.save(update_fields=["is_active"])

        self.stdout.write(
            self.style.SUCCESS(
                f"Merge selesai! Semua histori '{src.username}' dipindahkan ke '{dst.username}', "
                f"dan akun lama '{src.username}' telah dinonaktifkan."
            )
        )
