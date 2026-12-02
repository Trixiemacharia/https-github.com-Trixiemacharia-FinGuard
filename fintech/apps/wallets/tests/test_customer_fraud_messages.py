import re
from decimal import Decimal

import pytest
from django.urls import reverse
from rest_framework.test import APIClient

from apps.fraud.models import FraudCase, FraudReview, OutboxEvent
from apps.fraud.services import review_case
from apps.wallets import services
from apps.wallets.models import Transaction, Wallet
from apps.wallets.serializers import BeneficiarySerializer, TransactionSerializer, WalletSerializer

from .conftest import add_beneficiary, make_user

pytestmark = pytest.mark.django_db

FORBIDDEN = re.compile(r"fraud_score|fraud_flags|triggered_rules|riskassessment|new_beneficiary|amount_anomaly|drain_wallet|velocity|single_limit|daily_limit", re.I)


def assert_customer_safe(value):
    if isinstance(value, dict):
        for key, child in value.items():
            assert not FORBIDDEN.search(str(key)), key
            assert_customer_safe(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            assert_customer_safe(child)
    elif isinstance(value, str):
        assert not FORBIDDEN.search(value), value


def test_hold_and_resolution_notices_are_customer_safe(api, alice, bob):
    Wallet.objects.filter(user=alice).update(balance=Decimal("30000.00"))
    beneficiary = add_beneficiary(alice, bob, aged=False)
    response = api.post(reverse("wallet-transfer"), {"beneficiary": str(beneficiary.id), "amount": "29000", "description": "story only"}, format="json", HTTP_IDEMPOTENCY_KEY="safe-hold")
    assert response.status_code == 202
    notice = response.data["customer_notice"]
    assert notice["title"] == "We paused this transfer to protect you"
    assert "set aside from your available balance" in notice["detail"]
    assert "recipient has not received it" in notice["detail"]
    assert notice["status_label"] == "Pending review"
    assert "will complete shortly" not in str(response.data).lower()
    txn = Transaction.objects.get(reference=response.data["transaction"]["reference"])
    serialized = TransactionSerializer(txn, context={"wallet": alice.wallet}).data
    assert_customer_safe(serialized)
    assert_customer_safe(WalletSerializer(alice.wallet).data)
    assert_customer_safe(BeneficiarySerializer(beneficiary).data)
    assert_customer_safe(response.data)
    held_event = OutboxEvent.objects.get(user=alice, event_type="transaction.under_review")
    assert_customer_safe(held_event.payload)

    analyst = make_user("safe_analyst")
    review_case(case_id=FraudCase.objects.get(transaction=txn).pk, analyst=analyst,
                decision=FraudReview.Decision.REJECT, reason="Could not verify recipient")
    rejected_event = OutboxEvent.objects.filter(user=alice, event_type="transaction.rejected").latest("id")
    assert "returned to your available balance" in rejected_event.payload["customer_notice"]["detail"]
    assert_customer_safe(rejected_event.payload)


def test_block_rest_response_and_customer_event_are_safe(api, alice, bob):
    from apps.wallets import services as wallet_services

    wallet_services.deposit(wallet=alice.wallet, amount=Decimal("300000"))
    beneficiary = add_beneficiary(alice, bob)
    response = api.post(reverse("wallet-transfer"), {"beneficiary": str(beneficiary.id), "amount": "260000"}, format="json", HTTP_IDEMPOTENCY_KEY="safe-block")
    assert response.status_code == 403
    assert response.data["customer_notice"]["detail"] == "No money moved from your wallet."
    assert response.data["customer_notice"]["actions"] == ["secure_wallet", "contact_support"]
    assert_customer_safe(response.data)
    event = OutboxEvent.objects.get(user=alice, event_type="transaction.blocked")
    assert_customer_safe(event.payload)
    assert "score" not in str(event.payload).lower()


def test_review_approval_event_has_safe_resolution(api, alice, bob):
    Wallet.objects.filter(user=alice).update(balance=Decimal("30000.00"))
    beneficiary = add_beneficiary(alice, bob, aged=False)
    result = services.transfer(user=alice, beneficiary=beneficiary, amount=Decimal("29000"), idempotency_key="safe-approve")
    analyst = make_user("safe_approver")
    review_case(case_id=FraudCase.objects.get(transaction=result.txn).pk, analyst=analyst,
                decision=FraudReview.Decision.APPROVE, reason="Confirmed with customer")
    event = OutboxEvent.objects.filter(user=alice, event_type="transaction.completed").latest("id")
    assert event.payload["customer_notice"]["title"] == "Transfer approved"
    assert_customer_safe(event.payload)


def test_customer_support_settings_have_safe_defaults(settings):
    assert settings.SUPPORT_EMAIL == "support@example.test"
    assert settings.SUPPORT_PHONE == ""
