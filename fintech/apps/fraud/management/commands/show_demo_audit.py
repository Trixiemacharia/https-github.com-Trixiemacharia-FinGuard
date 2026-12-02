from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from apps.fraud.models import AuditLog, FraudCase


class Command(BaseCommand):
    help = "Print the read-only audit trail for one fraud case."

    def add_arguments(self, parser):
        parser.add_argument("case_reference")

    def handle(self, *args, **options):
        reference = options["case_reference"]
        try:
            case = FraudCase.objects.select_related("transaction").get(reference=reference)
        except FraudCase.DoesNotExist as exc:
            raise CommandError(f"No fraud case found for reference {reference}.") from exc
        rows = AuditLog.objects.filter(Q(case=case) | Q(transaction=case.transaction)).order_by("id")
        self.stdout.write(f"Case {case.reference} · transaction {case.transaction.reference} · status {case.status}")
        if not rows.exists():
            self.stdout.write("No case-linked audit entries.")
            return
        for row in rows:
            actor = row.actor.get_username() if row.actor_id else "system"
            self.stdout.write(f"#{row.pk} {row.action} · {row.actor_role}/{actor} · {row.created_at.isoformat()} · {row.metadata}")
