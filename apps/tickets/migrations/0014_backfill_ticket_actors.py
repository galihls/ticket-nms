from django.db import migrations


def backfill_ticket_actors(apps, schema_editor):
    """Isi updated_by dan closed_by pada tiket lama dari riwayat ActivityLog."""
    Ticket = apps.get_model("tickets", "Ticket")
    ActivityLog = apps.get_model("core", "ActivityLog")

    update_verbs = [
        "ticket_update",
        "ticket_reply",
        "ticket_note",
        "ticket_reopen",
        "ticket_close",
    ]

    latest_updater = {}
    latest_closer = {}

    logs = (
        ActivityLog.objects.filter(verb__in=update_verbs, actor__isnull=False)
        .exclude(target_label="")
        .order_by("-created_at")
        .values_list("target_label", "verb", "actor_id")
    )
    for number, verb, actor_id in logs:
        if number not in latest_updater:
            latest_updater[number] = actor_id
        if verb == "ticket_close" and number not in latest_closer:
            latest_closer[number] = actor_id

    for ticket in Ticket.objects.all().only("id", "number", "status", "updated_by_id", "closed_by_id"):
        update_fields = []
        if ticket.updated_by_id is None and ticket.number in latest_updater:
            ticket.updated_by_id = latest_updater[ticket.number]
            update_fields.append("updated_by")
        if ticket.status == "closed" and ticket.closed_by_id is None and ticket.number in latest_closer:
            ticket.closed_by_id = latest_closer[ticket.number]
            update_fields.append("closed_by")
        if update_fields:
            ticket.save(update_fields=update_fields)


def noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("tickets", "0013_ticket_closed_by_ticket_updated_by"),
        ("core", "0003_alter_activitylog_verb"),
    ]

    operations = [
        migrations.RunPython(backfill_ticket_actors, noop_reverse),
    ]
