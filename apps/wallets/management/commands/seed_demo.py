import random
from datetime import timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone
from freezegun import freeze_time
from unittest.mock import patch

from apps.fraud.models import FraudCase
from apps.fraud.services import review_case
from apps.users.models import OnboardingProfile
from apps.wallets import services
from apps.wallets.models import Beneficiary, Transaction


PASSWORD = "Demo#1234"
User = get_user_model()


class Command(BaseCommand):
    help = "Create deterministic FinGuard demo data through the wallet and fraud services."

    def handle(self, *args, **options):
        if User.objects.filter(email__endswith="@demo.finguard.test").exists():
            raise CommandError("Demo users already exist. Run `python manage.py flush --no-input` first.")
        random.seed(42)
        with patch("apps.fraud.events._dispatch"):
            with transaction.atomic():
                self._seed()

    def _user(self, username, name, staff=False, customer=True):
        first, _, last = name.partition(" ")
        user = User.objects.create_user(
            username=username, email=f"{username}@demo.finguard.test", password=PASSWORD,
            first_name=first, last_name=last, is_staff=staff,
        )
        if customer:
            OnboardingProfile.objects.create(
                user=user, status=OnboardingProfile.Status.APPROVED,
                phone_number="DEMO-000000", phone_verified_at=timezone.now(),
                email_verified_at=timezone.now(), identity_verified_at=timezone.now(),
                approved_at=timezone.now(), approval_method="manual",
            )
        wallet = services.ensure_wallet(user)
        return user

    def _beneficiary(self, owner, payee, nickname):
        return Beneficiary.objects.create(owner=owner, wallet=payee.wallet, nickname=nickname)

    def _deposit(self, user, amount, at):
        with freeze_time(at):
            return services.deposit(wallet=user.wallet, amount=Decimal(amount), description="Monthly salary")

    def _transfer(self, user, beneficiary, amount, description, at, key):
        with freeze_time(at):
            return services.transfer(
                user=user, beneficiary=beneficiary, amount=Decimal(amount), description=description,
                idempotency_key=key,
            ).txn

    def _seed(self):
        now = timezone.now()
        old_enough = now - timedelta(days=91)
        with freeze_time(old_enough):
            wanjiku = self._user("wanjiku", "Wanjiku Kamau")
            payees = {
                slug: self._user(slug, name, customer=True)
                for slug, name in (
                    ("mum", "Mum"), ("brian", "Brian Kamau"), ("landlord", "Landlord"),
                    ("naivas", "Naivas Market"), ("kplc", "KPLC Tokens"),
                    ("airtime", "Safaricom Airtime"), ("scammer", "Quick Verify"),
                    ("otieno", "Otieno Mwangi"),
                )
            }
            saved = {name: self._beneficiary(wanjiku, payees[name], nickname) for name, nickname in (
                ("mum", "Mum"), ("brian", "Brian"), ("landlord", "Landlord"), ("kplc", "KPLC"),
                ("naivas", "Naivas"), ("airtime", "Safaricom airtime"),
            )}
        # 90-day history: three salary credits and spaced, ordinary expenses.
        expenses = [
            ("Landlord", "Monthly rent", "25000.00", 2), ("KPLC Tokens", "Electricity tokens", "4500.00", 5),
            ("Naivas Market", "Groceries", "9000.00", 8), ("Mum", "Family support", "8000.00", 12),
            ("Safaricom Airtime", "Airtime", "1000.00", 15), ("Brian", "Family transfer", "6000.00", 19),
            ("Naivas Market", "Groceries", "12000.00", 23), ("KPLC Tokens", "Electricity tokens", "5000.00", 26),
            ("Naivas Market", "Groceries", "11000.00", 29), ("Mum", "Family support", "7000.00", 32),
            ("Safaricom Airtime", "Airtime", "1200.00", 35), ("Brian", "Family transfer", "7000.00", 38),
            ("Landlord", "Monthly rent", "25000.00", 42), ("Naivas Market", "Groceries", "14000.00", 45),
            ("KPLC Tokens", "Electricity tokens", "4500.00", 48), ("Mum", "Family support", "8000.00", 52),
            ("Safaricom Airtime", "Airtime", "900.00", 55), ("Naivas Market", "Groceries", "13000.00", 59),
            ("Brian", "Family transfer", "6000.00", 62), ("Landlord", "Monthly rent", "25000.00", 66),
            ("KPLC Tokens", "Electricity tokens", "5000.00", 69), ("Naivas Market", "Groceries", "14000.00", 73),
            ("Mum", "Family support", "9000.00", 76), ("Safaricom Airtime", "Airtime", "1100.00", 79),
            ("Brian", "Family transfer", "7000.00", 83), ("Naivas Market", "Groceries", "14000.00", 87),
            ("Naivas Market", "Weekly groceries", "17650.00", 4), ("Naivas Market", "Weekly groceries", "17650.00", 11),
            ("Naivas Market", "Weekly groceries", "17650.00", 18), ("Naivas Market", "Weekly groceries", "17650.00", 25),
            ("Naivas Market", "Weekly groceries", "17650.00", 34), ("Naivas Market", "Weekly groceries", "17650.00", 41),
            ("Naivas Market", "Weekly groceries", "17650.00", 47), ("Naivas Market", "Weekly groceries", "17650.00", 54),
            ("Naivas Market", "Weekly groceries", "17650.00", 63), ("Naivas Market", "Weekly groceries", "17650.00", 70),
            ("Naivas Market", "Weekly groceries", "17650.00", 77), ("Naivas Market", "Weekly groceries", "17650.00", 84),
            ("Brian", "Family shopping", "7000.00", 7), ("Mum", "Family support", "7000.00", 21),
            ("Brian", "Family shopping", "7000.00", 40), ("Mum", "Family support", "7000.00", 51),
            ("Brian", "Family shopping", "7000.00", 67), ("Mum", "Family support", "7000.00", 81),
        ]
        expenses.sort(key=lambda expense: expense[3])
        payee_for_history = {
            "Mum": "mum", "Brian": "brian", "Landlord": "landlord", "KPLC Tokens": "kplc",
            "Naivas Market": "naivas", "Safaricom Airtime": "airtime",
        }
        nairobi = ZoneInfo("Africa/Nairobi")
        local_now = timezone.localtime(now, nairobi)
        events = []
        for salary_day in (0, 30, 60):
            at = (local_now - timedelta(days=90 - salary_day)).replace(hour=8, minute=0, second=0, microsecond=0)
            events.append((at, "deposit", salary_day, "Monthly salary", "180000.00"))
        for index, (recipient, description, amount, day) in enumerate(expenses):
            at = (local_now - timedelta(days=90 - day)).replace(hour=12, minute=0, second=0, microsecond=0)
            events.append((at, "transfer", index, recipient, (description, amount)))
        events.sort(key=lambda event: event[0])
        highest_score = 0
        highest_rules = []
        history_count = 0
        for at, kind, index, recipient, details in events:
            if kind == "deposit":
                with freeze_time(at):
                    services.deposit(wallet=wanjiku.wallet, amount=Decimal(details), description="Monthly salary")
                continue
            description, amount = details
            local_at = at.astimezone(nairobi)
            if not 8 <= local_at.hour < 18:
                raise CommandError(f"History transfer at {local_at:%Y-%m-%d %H:%M %Z} is outside 08:00–18:00 Nairobi time.")
            txn = self._transfer(wanjiku, saved[payee_for_history[recipient]], amount, description, at, f"demo-history-{index:02d}")
            history_count += 1
            flags = [flag["code"] for flag in txn.fraud_flags]
            if txn.fraud_score > highest_score:
                highest_score, highest_rules = txn.fraud_score, flags
            if txn.status != Transaction.Status.COMPLETED or txn.fraud_score >= 30:
                raise CommandError(
                    f"History transfer {description} was {txn.status}, score {txn.fraud_score}; "
                    f"triggering rules: {', '.join(flags) or 'none'}"
                )
        wanjiku.wallet.refresh_from_db()
        expected_balance = Decimal("43000.00")
        if wanjiku.wallet.balance != expected_balance:
            raise CommandError(f"Wanjiku final balance is {wanjiku.wallet.balance}, expected {expected_balance}.")

        # Analyst group and permissions used by the existing fraud API.
        analysts = Group.objects.create(name="Fraud analysts")
        perms = Permission.objects.filter(content_type__app_label__in=("wallets", "fraud"), codename__in=("review_transaction", "assign_case"))
        analysts.permissions.set(perms)
        with freeze_time(old_enough):
            analyst = self._user("analyst", "Demo Analyst", staff=True, customer=False)
        analyst.groups.add(analysts)

        # Otieno's risky activity creates four genuine review cases and one block incident.
        for name in ("mum", "brian", "landlord", "naivas", "kplc", "airtime"):
            self._deposit(payees[name], "100000.00", now - timedelta(days=1))
        otieno = payees["otieno"]
        self._deposit(otieno, "200000.00", now - timedelta(days=1))
        for index, outcome in enumerate(("open", "open", "approve", "reject")):
            recipient = payees[("mum", "brian", "landlord", "naivas")[index]]
            at = now - timedelta(hours=8-index)
            with freeze_time(at - timedelta(minutes=1)):
                beneficiary = self._beneficiary(otieno, recipient, f"New payee {index}")
            txn = self._transfer(otieno, beneficiary, "25000.00", "Urgent payment", at, f"otieno-review-{index}")
            if txn.status != Transaction.Status.PENDING_REVIEW:
                raise CommandError(f"Expected Otieno review case; got {txn.status}, score {txn.fraud_score}.")
            case = txn.fraud_case
            if outcome == "approve":
                review_case(case_id=case.pk, analyst=analyst, decision="approve", reason="Verified demo payment")
            elif outcome == "reject":
                review_case(case_id=case.pk, analyst=analyst, decision="reject", reason="Recipient could not be verified")
        # Five attempts within ten minutes plus a new-beneficiary signal score 75 and block.
        with freeze_time(now - timedelta(days=2)):
            old_beneficiary = self._beneficiary(otieno, payees["airtime"], "Airtime")
        for index in range(5):
            self._transfer(otieno, old_beneficiary, "10.00", "Small test", now - timedelta(minutes=8-index), f"otieno-velocity-{index}")
        with freeze_time(now - timedelta(minutes=1)):
            fresh = self._beneficiary(otieno, payees["scammer"], "Quick Verify")
        blocked = self._transfer(otieno, fresh, "25000.00", "Verify", now, "otieno-block")
        if blocked.status != Transaction.Status.REJECTED or blocked.fraud_score < 70:
            raise CommandError(f"Expected blocked incident; got {blocked.status}, score {blocked.fraud_score}.")

        wanjiku.wallet.refresh_from_db()
        self.stdout.write(self.style.SUCCESS("Demo dataset created."))
        self.stdout.write(f"Wanjiku: KSh {wanjiku.wallet.balance}; history transfers={history_count}; all transactions={Transaction.objects.count()}")
        self.stdout.write(f"Highest history risk score: {highest_score} ({', '.join(highest_rules) or 'no rules triggered'}).")
        for status in FraudCase.objects.order_by().values_list("status", flat=True).distinct():
            self.stdout.write(f"Cases {status}: {FraudCase.objects.filter(status=status).count()}")
        self.stdout.write("Logins: wanjiku@demo.finguard.test / analyst@demo.finguard.test — password Demo#1234")
