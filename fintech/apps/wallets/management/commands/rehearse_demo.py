from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.fraud.services import review_case
from apps.wallets import fraud, services
from apps.wallets.models import Beneficiary, Transaction


class _RollbackDemo(Exception):
    pass


class Command(BaseCommand):
    help = "Run the three scripted demo scenarios. This consumes the demo dataset."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Run the real service flow inside a rolled-back transaction.")

    def handle(self, *args, **options):
        self.stdout.write(self.style.WARNING("WARNING: rehearsal consumes Wanjiku's demo balance and creates transfer records."))
        try:
            wanjiku = get_user_model().objects.get(email="wanjiku@demo.finguard.test")
            scammer = get_user_model().objects.get(email="scammer@demo.finguard.test")
            mum = get_user_model().objects.get(email="mum@demo.finguard.test")
        except get_user_model().DoesNotExist as exc:
            raise CommandError("Demo dataset is missing. Run `python manage.py seed_demo` first.") from exc

        if options["dry_run"]:
            try:
                with transaction.atomic():
                    self._run(wanjiku, scammer, mum, dry=True)
                    raise _RollbackDemo
            except _RollbackDemo:
                self.stdout.write(self.style.SUCCESS("Dry run complete; all database writes rolled back."))
            return
        self._run(wanjiku, scammer, mum, dry=False)

    def _line(self, label, txn):
        flags = ",".join(flag["code"] for flag in txn.fraud_flags) or "none"
        self.stdout.write(f"{label}: status={txn.status} fraud_score={txn.fraud_score} fraud_flags={flags}")

    def _run(self, wanjiku, scammer, mum, dry):
        mum_beneficiary = Beneficiary.objects.get(owner=wanjiku, wallet=mum.wallet)
        first = services.transfer(
            user=wanjiku, beneficiary=mum_beneficiary, amount=Decimal("1500.00"),
            description="Family support", idempotency_key="demo-rehearse-complete",
        ).txn
        self._line("COMPLETE (KSh 1,500 to Mum)", first)
        if first.status != Transaction.Status.COMPLETED:
            raise CommandError(f"Scenario 1 expected completed, got {first.status}: {first.fraud_flags}")

        # The scammer is deliberately absent from seed_demo beneficiaries. Create the new recipient now.
        scammer_beneficiary = Beneficiary.objects.create(owner=wanjiku, wallet=scammer.wallet, nickname="Quick Verify")
        second = services.transfer(
            user=wanjiku, beneficiary=scammer_beneficiary, amount=Decimal("40000.00"),
            description="URGENT: verify your account", idempotency_key="demo-rehearse-hold",
        ).txn
        self._line("HOLD (KSh 40,000 to Quick Verify)", second)
        if second.status != Transaction.Status.PENDING_REVIEW:
            raise CommandError(f"Scenario 2 expected pending_review, got {second.status}: {second.fraud_flags}")
        analyst = get_user_model().objects.get(email="analyst@demo.finguard.test")
        review_case(
            case_id=second.fraud_case.pk, analyst=analyst, decision="reject",
            reason="Recipient could not be verified",
        )

        # These three low-value successful sends complete five recent attempts in total,
        # so velocity joins the new-recipient and drain signals in the final scenario.
        for index in range(3):
            primer = services.transfer(
                user=wanjiku, beneficiary=mum_beneficiary, amount=Decimal("10.00"),
                description=f"Demo velocity check {index + 1}", idempotency_key=f"demo-rehearse-prime-{index + 1}",
            ).txn
            if primer.status != Transaction.Status.COMPLETED:
                raise CommandError(f"Velocity primer {index + 1} expected completed, got {primer.status}: {primer.fraud_flags}")

        third = services.transfer(
            user=wanjiku, beneficiary=scammer_beneficiary, amount=Decimal("41000.00"),
            description="URGENT: verify your account", idempotency_key="demo-rehearse-block",
        ).txn
        self._line("BLOCK (KSh 41,000 to Quick Verify)", third)
        if third.status != Transaction.Status.REJECTED:
            raise CommandError(f"Scenario 3 expected rejected, got {third.status}: {third.fraud_flags}")
        block_margin = third.fraud_score - fraud.conf.BLOCK_THRESHOLD
        if third.fraud_score < 80 or block_margin < 10:
            raise CommandError(f"Scenario 3 score {third.fraud_score} has insufficient block margin; expected at least 80.")
        self.stdout.write(f"Block margin: {block_margin} points above {fraud.conf.BLOCK_THRESHOLD} cutoff (velocity + new beneficiary + drain).")
        self.stdout.write(f"Review score margins: COMPLETE={first.fraud_score} (to 30: {30-first.fraud_score}, to 70: {70-first.fraud_score}); HOLD={second.fraud_score} (to 30: {second.fraud_score-30}, to 70: {70-second.fraud_score}); BLOCK={third.fraud_score} (to 30: {third.fraud_score-30}, to 70: {third.fraud_score-70}).")
