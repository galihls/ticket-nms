"""Perhitungan poin performa & leaderboard Top Agent.

Aturan poin:
- Membuka / membuat tiket (created_by)           : +1 poin
- Menutup tiket biasa (Low/Medium, belum aging)  : +1 poin
- Menutup tiket High Priority                    : +3 poin (pengganti close biasa)
  Kriteria High Priority: Level == High ATAU durasi saat ditutup >= 5 hari (PR/FR/CR)
  atau >= 60 hari (RC).
"""

from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from apps.core import charts
from apps.core.models import ActivityLog
from apps.tickets.models import Ticket

from .models import User

POINTS_CREATE = 1
POINTS_CLOSE_NORMAL = 1
POINTS_CLOSE_HIGH = 3


def is_high_priority_ticket(ticket):
    """True jika level tiket High ATAU durasinya melampaui ambang High Priority saat ditutup."""
    if ticket.priority == Ticket.Priority.HIGH:
        return True
    if ticket.opened_at:
        end_time = ticket.closed_at or ticket.updated_at or timezone.now()
        age = end_time - ticket.opened_at
        if ticket.ticket_type == Ticket.Type.RELOCATION:
            return age >= timedelta(days=60)
        return age >= timedelta(days=5)
    return False


def _historical_closers(ticket_numbers):
    """Fallback 1 query ke ActivityLog bila tiket lama masih memiliki closed_by=None."""
    if not ticket_numbers:
        return {}
    closers = {}
    logs = (
        ActivityLog.objects.filter(
            target_label__in=ticket_numbers,
            verb=ActivityLog.Verb.TICKET_CLOSE,
            actor__isnull=False,
        )
        .order_by("-created_at")
        .values_list("target_label", "actor_id")
    )
    for number, actor_id in logs:
        if number not in closers:
            closers[number] = actor_id
    return closers


def compute_agent_scores(start=None, end=None, company="", include_zero=True):
    """Hitung statistik & skor poin seluruh agent aktif untuk rentang waktu opsional.

    Jika `start` dan `end` bernilai None, seluruh histori tiket dari awal dihitung.
    """
    users = list(User.objects.filter(is_active=True).order_by("first_name", "last_name", "username"))
    by_id = {}
    for u in users:
        by_id[u.id] = {
            "id": u.id,
            "user": u,
            "name": u.display_name,
            "initials": u.initials,
            "email": u.email,
            "position": u.position or "Agent",
            "department": u.department,
            "shift_display": u.get_shift_display(),
            "is_superuser": u.is_superuser,
            "created": 0,
            "closed_normal": 0,
            "closed_high": 0,
            "closed": 0,
            "open": 0,
            "outstanding": 0,
            "total": 0,
            "points": 0,
            "rate": 0,
            "rank": None,
            "ticket_ids": set(),
        }

    tickets_qs = Ticket.objects.all()
    if company:
        tickets_qs = tickets_qs.filter(company=company)
    if start is not None and end is not None:
        tickets_qs = tickets_qs.filter(
            Q(opened_at__gte=start, opened_at__lte=end)
            | Q(closed_at__gte=start, closed_at__lte=end)
            | ~Q(status=Ticket.Status.CLOSED)
        ).distinct()

    tickets = list(
        tickets_qs.only(
            "id", "number", "ticket_type", "status", "priority",
            "opened_at", "closed_at", "updated_at",
            "created_by_id", "updated_by_id", "closed_by_id", "assignee_id",
        )
    )

    missing_closers = [
        t.number for t in tickets
        if t.status == Ticket.Status.CLOSED and t.closed_by_id is None
    ]
    fallback_closers = _historical_closers(missing_closers)

    for t in tickets:
        in_open_range = (
            start is None or end is None
            or (t.opened_at is not None and start <= t.opened_at <= end)
        )
        close_ts = t.closed_at or t.updated_at
        in_close_range = (
            start is None or end is None
            or (close_ts is not None and start <= close_ts <= end)
        )

        # 1. Poin Open / Create (+1)
        if t.created_by_id in by_id and in_open_range:
            rec = by_id[t.created_by_id]
            rec["created"] += 1
            rec["points"] += POINTS_CREATE
            rec["ticket_ids"].add(t.id)

        # 2. Beban aktif Open / Outstanding (untuk konteks workload agent)
        if t.status in (Ticket.Status.OPEN, Ticket.Status.OUTSTANDING):
            owner_id = t.assignee_id or t.updated_by_id or t.created_by_id
            if owner_id in by_id:
                rec = by_id[owner_id]
                if t.status == Ticket.Status.OPEN:
                    rec["open"] += 1
                else:
                    rec["outstanding"] += 1
                rec["ticket_ids"].add(t.id)

        # 3. Poin Closed (+1 normal, +3 High Priority)
        if t.status == Ticket.Status.CLOSED and in_close_range:
            closer_id = t.closed_by_id or fallback_closers.get(t.number) or t.assignee_id
            if closer_id in by_id:
                rec = by_id[closer_id]
                rec["closed"] += 1
                if is_high_priority_ticket(t):
                    rec["closed_high"] += 1
                    rec["points"] += POINTS_CLOSE_HIGH
                else:
                    rec["closed_normal"] += 1
                    rec["points"] += POINTS_CLOSE_NORMAL
                rec["ticket_ids"].add(t.id)

    results = []
    for rec in by_id.values():
        rec["total"] = len(rec["ticket_ids"])
        rec["high_points"] = rec["closed_high"] * POINTS_CLOSE_HIGH
        handled_pool = rec["open"] + rec["outstanding"] + rec["closed"]
        rec["rate"] = round(rec["closed"] * 100 / handled_pool) if handled_pool else 0
        rec["bar"] = charts.stacked_bar([
            ("open", "Open", rec["open"]),
            ("outstanding", "Outstanding", rec["outstanding"]),
            ("closed", "Close", rec["closed"]),
        ], total=handled_pool)
        del rec["ticket_ids"]
        if include_zero or rec["points"] > 0 or rec["total"] > 0:
            results.append(rec)

    results.sort(
        key=lambda a: (
            -a["points"],
            -a["closed_high"],
            -a["closed"],
            -a["created"],
            a["name"].lower(),
        )
    )

    rank = 1
    for rec in results:
        if rec["points"] > 0:
            rec["rank"] = rank
            rank += 1

    top_agents = [a for a in results if a["points"] > 0][:3]
    summary = {
        "total_agents": len(results),
        "active_scorers": sum(1 for a in results if a["points"] > 0),
        "total_points": sum(a["points"] for a in results),
        "total_created": sum(a["created"] for a in results),
        "total_closed": sum(a["closed"] for a in results),
        "total_closed_high": sum(a["closed_high"] for a in results),
    }
    return results, top_agents, summary
