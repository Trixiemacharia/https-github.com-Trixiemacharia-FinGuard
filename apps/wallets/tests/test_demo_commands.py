from decimal import Decimal
from io import StringIO
from zoneinfo import ZoneInfo

import pytest
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.core.management import call_command, CommandError
from django.db.models import Sum
from django.utils import timezone

from apps.fraud.models import FraudCase, OutboxEvent
from apps.wallets.models import Beneficiary, LedgerEntry, Transaction, Wallet


pytestmark = pytest.mark.django_db(transaction=True)


def seed():
    call_command("seed_demo", verbosity=0)


def test_seed_demo_data_and_refuses_a_second_run():
    seed()
    wanjiku = Wallet.objects.get(user__email="wanjiku@demo.finguard.test")
    assert wanjiku.balance == Decimal("43000.00")
    assert not Wallet.objects.filter(balance__lt=0).exists()
    assert not Beneficiary.objects.filter(owner=wanjiku.user, wallet__user__email="scammer@demo.finguard.test").exists()
    assert not Transaction.objects.filter(sender_wallet=wanjiku).exclude(status=Transaction.Status.COMPLETED).exists()
    assert not Transaction.objects.filter(sender_wallet=wanjiku, fraud_score__gte=30).exists()
    nairobi = ZoneInfo("Africa/Nairobi")
    assert all(8 <= timezone.localtime(tx.created_at, nairobi).hour < 18 for tx in Transaction.objects.filter(sender_wallet=wanjiku))
    first_history = Transaction.objects.filter(sender_wallet=wanjiku).order_by("created_at").first()
    assert Beneficiary.objects.filter(owner=wanjiku.user).exclude(created_at__lt=first_history.created_at).count() == 0

    for wallet in Wallet.objects.all():
        credit = LedgerEntry.objects.filter(wallet=wallet, direction=LedgerEntry.Direction.CREDIT).aggregate(total=Sum("amount"))["total"] or Decimal("0")
        debit = LedgerEntry.objects.filter(wallet=wallet, direction=LedgerEntry.Direction.DEBIT).aggregate(total=Sum("amount"))["total"] or Decimal("0")
        assert wallet.balance == credit - debit

    assert FraudCase.objects.filter(kind=FraudCase.Kind.REVIEW, status=FraudCase.Status.OPEN).count() == 2
    assert FraudCase.objects.filter(kind=FraudCase.Kind.REVIEW, status=FraudCase.Status.APPROVED).count() == 1
    assert FraudCase.objects.filter(kind=FraudCase.Kind.REVIEW, status=FraudCase.Status.REJECTED).count() == 1
    assert FraudCase.objects.filter(kind=FraudCase.Kind.INCIDENT).count() == 1
    analyst = get_user_model().objects.get(email="analyst@demo.finguard.test")
    assert analyst.has_perm("wallets.review_transaction")
    assert analyst.has_perm("fraud.assign_case")
    with pytest.raises(CommandError, match="flush --no-input"):
        seed()


def test_rehearsal_produces_all_three_expected_outcomes():
    seed()
    rehearsal_output = StringIO()
    call_command("rehearse_demo", stdout=rehearsal_output, verbosity=0)
    output = rehearsal_output.getvalue()
    assert "COMPLETE (KSh 1,500 to Mum): status=completed fraud_score=0" in output
    assert "HOLD (KSh 40,000 to Quick Verify): status=pending_review fraud_score=55" in output
    assert "BLOCK (KSh 41,000 to Quick Verify): status=rejected fraud_score=95" in output
    assert Transaction.objects.get(idempotency_key="demo-rehearse-complete").status == Transaction.Status.COMPLETED
    assert Transaction.objects.get(idempotency_key="demo-rehearse-hold").status == Transaction.Status.REJECTED  # analyst rejected it
    assert Transaction.objects.get(idempotency_key="demo-rehearse-block").status == Transaction.Status.REJECTED
    # The HOLD response's original state is retained in its genuine assessment and decision audit.
    held = Transaction.objects.get(idempotency_key="demo-rehearse-hold")
    assert held.assessments.first().recommended_action == "review"
    audit_output = StringIO()
    call_command("show_demo_audit", held.fraud_case.reference, stdout=audit_output, verbosity=0)
    assert "risk.assessed" in audit_output.getvalue()
    assert "case.rejectd" in audit_output.getvalue()


def test_rehearsal_dry_run_rolls_back_rows_and_outbox_dispatch():
    seed()
    before = (
        Transaction.objects.count(), FraudCase.objects.count(), Beneficiary.objects.count(),
        OutboxEvent.objects.count(), Wallet.objects.get(user__email="wanjiku@demo.finguard.test").balance,
    )
    with patch("apps.fraud.events._dispatch") as dispatch:
        call_command("rehearse_demo", "--dry-run", verbosity=0)
    dispatch.assert_not_called()
    after = (
        Transaction.objects.count(), FraudCase.objects.count(), Beneficiary.objects.count(),
        OutboxEvent.objects.count(), Wallet.objects.get(user__email="wanjiku@demo.finguard.test").balance,
    )
    assert after == before
