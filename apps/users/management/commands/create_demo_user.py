from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from apps.savings.models import SavingsGoal
from apps.wallets import services
from apps.wallets.models import Beneficiary


class Command(BaseCommand):
    help = "Create a local demo account with a funded wallet, activity, savings goal and fraud review access."

    def add_arguments(self, parser):
        parser.add_argument("--username", default="demo")
        parser.add_argument("--email", default="demo@example.test")
        parser.add_argument("--password", default="FinGuardDemo!2026")

    @transaction.atomic
    def handle(self, *args, username, email, password, **options):
        User = get_user_model()
        user, created = User.objects.get_or_create(
            username=username,
            defaults={"email": email, "is_active": True},
        )
        if not created and user.email != email:
            user.email = email
        user.is_active = True
        user.is_staff = True
        user.mfa_enabled = False
        user.set_password(password)
        user.save()

        wallet = services.ensure_wallet(user)
        if wallet.balance == 0:
            services.deposit(wallet=wallet, amount=Decimal("25000.00"), description="Demo opening balance")
        wallet.refresh_from_db(fields=["balance"])

        recipient, _ = User.objects.get_or_create(
            username=f"{username}_recipient",
            defaults={"email": f"{username}.recipient@example.test", "is_active": True},
        )
        recipient.set_password(password)
        recipient.save()
        recipient_wallet = services.ensure_wallet(recipient)
        Beneficiary.objects.get_or_create(owner=user, wallet=recipient_wallet, defaults={"nickname": "Demo recipient"})

        SavingsGoal.objects.get_or_create(
            user=user,
            name="Emergency fund",
            defaults={"target_amount": Decimal("50000.00"), "saved_amount": Decimal("5000.00"), "target_date": timezone.localdate().replace(month=12, day=31)},
        )
        analyst_group, _ = Group.objects.get_or_create(name="FRAUD_ANALYST")
        from django.contrib.auth.models import Permission
        review_permission = Permission.objects.get(content_type__app_label="wallets", codename="review_transaction")
        analyst_group.permissions.add(review_permission)
        user.groups.add(analyst_group)

        self.stdout.write(self.style.SUCCESS(
            f"Demo account ready: username={username} password={password}; "
            f"email={email}; wallet={wallet.account_number} balance={wallet.balance} KES."
        ))
        self.stdout.write("Local-only companion recipient and FRAUD_ANALYST access are enabled for feature walkthroughs.")
