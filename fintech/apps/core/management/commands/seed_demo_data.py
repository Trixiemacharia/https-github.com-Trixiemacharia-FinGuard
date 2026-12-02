"""Seed six months of realistic activity for the local demo account so every screen has something to show.

Local development only. Re-running resets the seeded personas and rebuilds them; real M-Pesa sandbox
deposits made by the demo user are kept and replayed into the ledger.

History is written through the ledger (so balances always equal credits - debits) and then backdated.
The most recent fraud scenarios go through the live transfer, fraud-scoring and review services, so their
risk scores, cases and alerts are produced by the real engine rather than hand-written.
"""
import random
import secrets
import uuid
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.fraud import services as fraud_services
from apps.fraud.models import AuditLog, FraudCase, FraudReview, OutboxEvent, RiskAssessment
from apps.insights import services as insight_services
from apps.insights.models import FinancialCalendarEntry, RecurringPayment, TransactionCategory
from apps.payments.models import MpesaPayment
from apps.savings.models import SavingsContribution, SavingsGoal, SavingsSchedule
from apps.wallets import ledger
from apps.wallets import services as wallet_services
from apps.wallets.models import Beneficiary, LedgerEntry, Transaction, Wallet, WalletSecurityEvent

TZ = ZoneInfo("Africa/Nairobi")
SEED_DOMAIN = "seed.finguard.test"
SEED_KEY = "seed-"
DEMO_PHONE = "254708374149"  # Safaricom's public sandbox test MSISDN
D = Decimal

# username: (first name, last name) - payees the demo account pays from its wallet.
MERCHANTS = {
    "kilimani_heights": ("Kilimani Heights", "Management"),
    "volt_fitness": ("Volt", "Fitness"),
    "safaricom_home": ("Safaricom", "Home"),
    "safaricom_airtime": ("Safaricom", "Airtime"),
    "netflix_ke": ("Netflix", "Kenya"),
    "kplc_prepaid": ("KPLC", "Prepaid"),
    "nairobi_water": ("Nairobi", "Water"),
    "wanawake_chama": ("Wanawake", "Investment Group"),
    "naivas": ("Naivas", "Supermarket"),
    "quickmart": ("Quickmart", "Supermarket"),
    "mama_mboga_jane": ("Jane", "Akinyi"),
    "uber_ke": ("Uber", "Kenya"),
    "bolt_ke": ("Bolt", "Kenya"),
    "java_house": ("Java", "House"),
    "artcaffe": ("Artcaffe", "Westlands"),
    "talisman": ("Talisman", "Restaurant"),
    "jumia_ke": ("Jumia", "Kenya"),
    "sarit_centre": ("Sarit", "Centre"),
    "goodlife_pharmacy": ("Goodlife", "Pharmacy"),
    "aga_khan_hospital": ("Aga Khan", "Hospital"),
    "strathmore_uni": ("Strathmore", "University"),
    "hotpoint_ke": ("Hotpoint", "Appliances"),
    "safaricom_shop": ("Safaricom", "Shop"),
    "grace_wanjiru": ("Grace", "Wanjiru"),  # Mum
    "quickdeals_ke": ("Quick", "Deals"),  # unknown online seller (rejected in September)
    "autoland_motors": ("Autoland", "Motors"),  # live transfer held for review today
}
# username: (first, last, opening deposit) - other customers whose transfers feed the fraud queue.
CUSTOMERS = {
    "kevin_mwangi": ("Kevin", "Mwangi", D("55000")),
    "peter_kamau": ("Peter", "Kamau", D("40000")),
    "faith_njeri": ("Faith", "Njeri", D("40000")),
    "lucy_achieng": ("Lucy", "Achieng", D("70000")),
    "james_kariuki": ("James", "Kariuki", D("30000")),
    "samuel_kamau": ("Samuel", "Kamau", D("0")),
    "landlord_mutua": ("Joseph", "Mutua", D("0")),
    "fastcash_agent": ("FastCash", "Agent", D("0")),  # young mule wallet
}

User = get_user_model()


class Command(BaseCommand):
    help = "Reset and seed six months of demo data (wallet, payments, insights, savings, fraud). DEBUG only."

    def add_arguments(self, parser):
        parser.add_argument("--username", default="demo")
        parser.add_argument("--password", default="FinGuardDemo!2026")

    def handle(self, *args, username, password, **options):
        if not settings.DEBUG:
            raise CommandError("seed_demo_data is for local development only (DEBUG=True).")
        try:
            demo = User.objects.get(username=username)
        except User.DoesNotExist as exc:
            raise CommandError(f"User '{username}' not found. Run create_demo_user first.") from exc

        self.rng = random.Random(20261130)
        self.now = timezone.now()
        self.today = self.now.astimezone(TZ).date()
        self.password = password
        self.skipped = []

        with transaction.atomic():
            self._setup_people(demo)
            self._reset()
            self._build_history()
            self._savings()
            self._insights()
            self._planning_and_security()
            self._live_fraud_scenarios()
        self._report()

    # --- people -------------------------------------------------------------------------------------------------

    def _person(self, username, first, last, *, login=False, created=None):
        user, _ = User.objects.get_or_create(username=username, defaults={"email": f"{username}@{SEED_DOMAIN}"})
        user.first_name, user.last_name, user.is_active = first, last, True
        if login:
            user.set_password(self.password)
        else:
            user.set_unusable_password()
        user.save()
        wallet = wallet_services.ensure_wallet(user)
        Wallet.objects.filter(pk=wallet.pk).update(created_at=created or self._dt(date(2026, 5, 20), 9))
        return user

    def _setup_people(self, demo):
        demo.first_name, demo.last_name = "Amina", "Wanjiru"
        demo.save(update_fields=["first_name", "last_name"])
        Wallet.objects.filter(user=demo).update(created_at=self._dt(date(2026, 5, 20), 9))
        self.demo = demo
        self.brian = self._person("demo_recipient", "Brian", "Otieno", login=True)
        self.analyst = self._person("analyst_otieno", "Daniel", "Otieno", login=True)
        self.analyst.is_staff = True
        self.analyst.save(update_fields=["is_staff"])
        group, _ = Group.objects.get_or_create(name="FRAUD_ANALYST")
        group.permissions.add(Permission.objects.get(content_type__app_label="wallets", codename="review_transaction"))
        for user in (demo, self.analyst):
            user.groups.add(group)
        demo.is_staff = True
        demo.save(update_fields=["is_staff"])

        self.m = {key: self._person(key, *names) for key, names in MERCHANTS.items()}
        self.c = {}
        for key, (first, last, _opening) in CUSTOMERS.items():
            created = self.now - timedelta(days=3) if key == "fastcash_agent" else None
            self.c[key] = self._person(key, first, last, login=key != "fastcash_agent", created=created)

        self.users = [demo, self.brian, self.analyst, *self.m.values(), *self.c.values()]
        self.wallets = {u.pk: Wallet.objects.get(user=u) for u in self.users}

    def w(self, user):
        return self.wallets[user.pk]

    # --- reset --------------------------------------------------------------------------------------------------

    def _reset(self):
        wallet_ids = [w.pk for w in self.wallets.values()]
        keep = list(MpesaPayment.objects.filter(user=self.demo, transaction__isnull=False)
                    .exclude(idempotency_key__startswith=SEED_KEY).values_list("transaction_id", flat=True))
        self.kept = list(Transaction.objects.filter(pk__in=keep).order_by("created_at"))
        txns = Transaction.objects.filter(Q(sender_wallet__in=wallet_ids) | Q(receiver_wallet__in=wallet_ids)).exclude(pk__in=keep)
        txn_ids = list(txns.values_list("pk", flat=True))
        refs = set(txns.values_list("reference", flat=True))
        cases = FraudCase.objects.filter(transaction__in=txn_ids)
        case_refs = set(cases.values_list("reference", flat=True))

        AuditLog.objects.filter(Q(transaction__in=txn_ids) | Q(case__in=cases)).delete()
        FraudReview.objects.filter(case__in=cases).delete()
        cases.delete()
        RiskAssessment.objects.filter(transaction__in=txn_ids).delete()
        stale_alerts = [e.pk for e in OutboxEvent.objects.filter(audience=OutboxEvent.Audience.ANALYST)
                        if e.payload.get("transaction") in refs or e.payload.get("case") in case_refs]
        OutboxEvent.objects.filter(Q(pk__in=stale_alerts) | Q(user__in=self.users)).delete()
        SavingsContribution.objects.filter(user__in=self.users).delete()
        SavingsSchedule.objects.filter(user__in=self.users).delete()
        SavingsGoal.objects.filter(user__in=self.users).delete()
        RecurringPayment.objects.filter(wallet__in=wallet_ids).delete()
        FinancialCalendarEntry.objects.filter(wallet__in=wallet_ids).delete()
        TransactionCategory.objects.filter(wallet__in=wallet_ids).delete()
        MpesaPayment.objects.filter(user__in=self.users, idempotency_key__startswith=SEED_KEY).delete()
        LedgerEntry.objects.filter(wallet__in=wallet_ids).delete()
        Transaction.objects.filter(pk__in=txn_ids).delete()
        Beneficiary.objects.filter(owner__in=self.users).delete()
        WalletSecurityEvent.objects.filter(wallet__in=wallet_ids).delete()
        Wallet.objects.filter(pk__in=wallet_ids).update(balance=D("0.00"), is_frozen=False)
        for wallet in self.wallets.values():
            wallet.refresh_from_db()

    # --- low-level writers (all backdated) ------------------------------------------------------------------------

    @staticmethod
    def _dt(day, hour, minute=0):
        return datetime.combine(day, time(hour, minute), TZ)

    def _rand_dt(self, day, start=7, end=21):
        return self._dt(day, self.rng.randint(start, end - 1), self.rng.randint(0, 59))

    def _stamp(self, txn, at, entries=()):
        Transaction.objects.filter(pk=txn.pk).update(created_at=at, updated_at=at)
        LedgerEntry.objects.filter(pk__in=[e.pk for e in entries]).update(created_at=at)
        txn.created_at = at

    def _deposit(self, user, amount, description, at, memo="deposit"):
        wallet = self.w(user)
        txn = Transaction.objects.create(type=Transaction.Type.DEPOSIT, receiver_wallet=wallet, amount=amount,
                                         currency=wallet.currency, description=description,
                                         status=Transaction.Status.COMPLETED)
        entry = ledger.post(wallet, txn, ledger.CREDIT, amount, memo=memo)
        self._stamp(txn, at, [entry])
        return txn

    def _mpesa(self, user, amount, at, status=MpesaPayment.Status.SUCCESSFUL):
        payment = MpesaPayment.objects.create(
            user=user, wallet=self.w(user), idempotency_key=f"{SEED_KEY}{uuid.uuid4().hex}",
            request_fingerprint=secrets.token_hex(32), phone_number=DEMO_PHONE, amount=amount, status=status,
            merchant_request_id=f"{self.rng.randint(10000, 99999)}-{self.rng.randint(1000000, 9999999)}-1",
            checkout_request_id=f"ws_CO_{at:%d%m%Y%H%M%S}{self.rng.randint(100000000, 999999999)}",
        )
        if status == MpesaPayment.Status.SUCCESSFUL:
            receipt = "T" + "".join(self.rng.choice("ABCDEFGHJKLMNPQRSTUVWXYZ0123456789") for _ in range(9))
            payment.transaction = self._deposit(user, amount, f"M-Pesa deposit {receipt}", at, memo="mpesa_deposit")
            payment.mpesa_receipt_number, payment.result_code = receipt, 0
            payment.result_desc = "The service request is processed successfully."
        elif status == MpesaPayment.Status.CANCELLED:
            payment.result_code, payment.result_desc = 1032, "Request cancelled by user"
        else:
            payment.result_code, payment.result_desc = 1037, "DS timeout user cannot be reached"
        payment.save()
        MpesaPayment.objects.filter(pk=payment.pk).update(created_at=at, updated_at=at + timedelta(seconds=40))

    def _assess(self, txn, at, *, score=0, flags=(), action="allow"):
        category = {"allow": "low", "review": "medium", "block": "high"}[action]
        assessment = RiskAssessment.objects.create(
            transaction=txn, score=score, category=category, recommended_action=action,
            triggered_rules=[f["code"] for f in flags], reasons=list(flags), engine_version="wallet-rules-1")
        logs = [AuditLog.objects.create(actor_role="system", action="risk.assessed", transaction=txn,
                                        metadata={"score": score, "category": category, "engine": "wallet-rules-1"}),
                AuditLog.objects.create(actor_role="system", action=f"transfer.{txn.status}", transaction=txn,
                                        metadata={"amount": str(txn.amount), "currency": txn.currency})]
        RiskAssessment.objects.filter(pk=assessment.pk).update(created_at=at)
        AuditLog.objects.filter(pk__in=[log.pk for log in logs]).update(created_at=at)
        return assessment

    def _pay(self, sender, receiver, amount, description, at, *, category=None):
        """A completed wallet-to-wallet transfer that already happened."""
        amount = D(amount)
        src, dst = self.w(sender), self.w(receiver)
        if src.balance < amount:
            self.skipped.append(f"{at:%Y-%m-%d} {description} {amount}")
            return None
        txn = Transaction.objects.create(
            type=Transaction.Type.TRANSFER, sender_wallet=src, receiver_wallet=dst, amount=amount, currency=src.currency,
            description=description, status=Transaction.Status.COMPLETED, idempotency_key=f"{SEED_KEY}{uuid.uuid4().hex}",
            fraud_score=0, fraud_flags=[])
        entries = [ledger.post(src, txn, ledger.DEBIT, amount, memo="transfer"),
                   ledger.post(dst, txn, ledger.CREDIT, amount, memo="transfer")]
        self._stamp(txn, at, entries)
        self._assess(txn, at)
        if category:
            TransactionCategory.objects.create(wallet=src, transaction=txn, category=category, is_manual=True)
        return txn

    def _beneficiary(self, owner, user, nickname, at):
        item, _ = Beneficiary.objects.get_or_create(owner=owner, wallet=self.w(user), defaults={"nickname": nickname})
        Beneficiary.objects.filter(pk=item.pk).update(created_at=at)
        item.refresh_from_db()
        return item

    # --- six months of history -----------------------------------------------------------------------------------

    def _months(self):
        cursor = date(2026, 6, 1)
        while cursor <= self.today:
            yield cursor
            cursor = date(cursor.year + (cursor.month == 12), cursor.month % 12 + 1, 1)

    def _day(self, month, day):
        """A day in `month` clamped to the month and to history (strictly before today)."""
        from calendar import monthrange
        target = month.replace(day=min(day, monthrange(month.year, month.month)[1]))
        return target if target < self.today else None

    def _payday(self, month):
        day = self._day(month, 25)
        while day and day.weekday() >= 5:
            day -= timedelta(days=1)
        return day

    def _build_history(self):
        demo, brian, m, rng = self.demo, self.brian, self.m, self.rng
        events = []  # (datetime, callable) applied in time order so balances never go negative

        def at(day, fn, start=7, end=21):
            if day:
                events.append((self._rand_dt(day, start, end), fn))

        def pay(receiver, amount, description, category=None):
            return lambda when: self._pay(demo, receiver, amount, description, when, category=category)

        start = date(2026, 5, 25)
        events.append((self._dt(start, 8, 15), lambda when: self._deposit(demo, D("128000"), "Salary - Savannah Analytics Ltd", when)))
        events.append((self._dt(date(2026, 5, 20), 10), lambda when: self._deposit(brian, D("120000"), "Client payments - Otieno Creative Studio", when)))
        for key, (_f, _l, opening) in CUSTOMERS.items():
            if opening:
                events.append((self.now - timedelta(days=self.rng.randint(38, 55), hours=3),
                               lambda when, u=self.c[key], a=opening: self._deposit(u, a, "Salary", when)))

        for month in self._months():
            payday = self._payday(month)
            at(payday, lambda when: self._deposit(demo, D("128000"), "Salary - Savannah Analytics Ltd", when), 8, 10)
            at(self._day(month, 3), lambda when: self._deposit(brian, D("90000"), "Client payments - Otieno Creative Studio", when))
            for day in rng.sample(range(7, 22), 2):
                at(self._day(month, day), lambda when, a=rng.choice([6500, 9000, 12000, 15500]):
                   self._pay(brian, demo, a, "Freelance design work", when))
            for day in rng.sample(range(4, 24), rng.choice([1, 2])):
                at(self._day(month, day), lambda when, a=D(rng.choice([1000, 1500, 2000, 3000, 5000])): self._mpesa(demo, a, when))

            # Fixed monthly bills: identical description and amount, so recurring detection picks them up.
            at(self._day(month, 1), pay(m["kilimani_heights"], 32000, "Rent - Kilimani Heights apartment"), 9, 11)
            at(self._day(month, 2), pay(m["volt_fitness"], 4500, "Gym membership - Volt Fitness", "health"))
            at(self._day(month, 5), pay(m["safaricom_home"], 4100, "Safaricom Home Fibre internet"))
            at(self._day(month, 12), pay(m["netflix_ke"], 1100, "Netflix subscription"))
            if month >= date(2026, 7, 1):
                at(self._day(month, 15), pay(m["wanawake_chama"], 3000, "Chama contribution - Wanawake Investment", "transfers"))
            at(self._day(month, 28), pay(m["grace_wanjiru"], 7000, "Send to Mum - monthly support", "transfers"))

            # Variable bills and day-to-day spending.
            at(self._day(month, 10), pay(m["nairobi_water"], rng.randrange(650, 1150, 50), "Water bill - Nairobi Water"))
            for day in (8, 22):
                at(self._day(month, day), pay(m["kplc_prepaid"], rng.randrange(1500, 3300, 100), "KPLC electricity tokens"))
            for day in rng.sample(range(1, 29), 3):
                at(self._day(month, day), pay(m["safaricom_airtime"], rng.randrange(150, 1000, 5), "Safaricom airtime top-up"))
            for day in rng.sample(range(1, 29), 3):
                at(self._day(month, day), pay(m["naivas"], rng.randrange(2200, 6800, 10), "Naivas Supermarket groceries"), 10, 20)
            at(self._day(month, rng.randint(1, 28)), pay(m["quickmart"], rng.randrange(1500, 3500, 10), "Quickmart supermarket"))
            for day in (3, 10, 17, 24):
                at(self._day(month, day + rng.randint(0, 2)), pay(m["mama_mboga_jane"], rng.randrange(350, 900, 5), "Mama Mboga market - Jane"), 7, 9)
            for day in rng.sample(range(1, 29), 5):
                at(self._day(month, day), pay(m["uber_ke"], rng.randrange(450, 1400), "Uber trip"))
            for day in rng.sample(range(1, 29), 4):
                at(self._day(month, day), pay(m["bolt_ke"], rng.randrange(300, 900), "Bolt ride"))
            for day in rng.sample(range(1, 29), 4):
                at(self._day(month, day), pay(m["java_house"], rng.randrange(450, 850, 10), "Java House coffee"), 8, 11)
            for day in rng.sample(range(1, 29), 2):
                at(self._day(month, day), pay(m["artcaffe"], rng.randrange(1200, 2400, 10), "Lunch - Artcaffe"), 12, 14)
            if month.month % 2 == 0:
                at(self._day(month, rng.randint(14, 27)), pay(m["talisman"], rng.randrange(3800, 6500, 10), "Dinner - Talisman restaurant"), 19, 22)
                at(self._day(month, rng.randint(1, 28)), pay(m["sarit_centre"], rng.randrange(3000, 9000, 10), "Sarit Centre mall shopping"))
            at(self._day(month, rng.randint(1, 28)), pay(m["jumia_ke"], rng.randrange(1800, 8500, 10), "Jumia online store order"))
            at(self._day(month, rng.randint(1, 28)), pay(m["goodlife_pharmacy"], rng.randrange(450, 2800, 10), "Goodlife pharmacy"))

        # One-off moments that give the insights something to talk about.
        at(date(2026, 8, 3), pay(m["strathmore_uni"], 18000, "Data analytics course - Strathmore University"))
        at(date(2026, 10, 3), pay(m["strathmore_uni"], 18000, "Data analytics course - Strathmore University"))
        at(date(2026, 9, 17), pay(m["aga_khan_hospital"], 6800, "Clinic visit - Aga Khan hospital"))
        events.append((self._dt(date(2026, 9, 6), 11, 20), pay(m["safaricom_shop"], 25500, "Samsung Galaxy A55 - Safaricom shop")))
        events.append((self._dt(date(2026, 11, 14), 15, 5), pay(m["hotpoint_ke"], 74999, "Laptop - Hotpoint Appliances store")))
        events.append((self._dt(date(2026, 9, 9), 23, 10), self._rejected_deal))
        # A cancelled and a timed-out STK push for the payments list.
        events.append((self._dt(date(2026, 8, 19), 18, 2), lambda when: self._mpesa(demo, D("2500"), when, MpesaPayment.Status.CANCELLED)))
        events.append((self._dt(date(2026, 10, 21), 7, 45), lambda when: self._mpesa(demo, D("4000"), when, MpesaPayment.Status.TIMED_OUT)))

        # Peter's normal small payments in the last month (gives the amount-anomaly rule a baseline later).
        for days_ago in (25, 18, 11, 4):
            events.append((self.now - timedelta(days=days_ago, hours=2),
                           lambda when, a=self.rng.randrange(1800, 2300, 10): self._pay(self.c["peter_kamau"], m["naivas"], a, "Groceries - Naivas", when)))

        # Savings movements are interleaved with spending so they hit the wallet in the right order.
        events.extend(self._savings_events())

        events.sort(key=lambda item: item[0])
        for when, fn in events:
            if when < self.now:
                fn(when)

        # Real sandbox deposits made earlier today are replayed last, at their original time.
        for txn in self.kept:
            entry = ledger.post(self.w(demo), txn, ledger.CREDIT, txn.amount, memo="mpesa_deposit")
            LedgerEntry.objects.filter(pk=entry.pk).update(created_at=txn.created_at)

        # Beneficiaries the demo account has saved.
        for user, nickname in ((m["kilimani_heights"], "Landlord - Kilimani Heights"), (m["grace_wanjiru"], "Mum"),
                               (brian, "Brian Otieno (client)"), (m["wanawake_chama"], "Wanawake Chama"),
                               (m["mama_mboga_jane"], "Mama Mboga Jane"), (m["volt_fitness"], "Volt Fitness")):
            self._beneficiary(demo, user, nickname, self._dt(date(2026, 5, 26), 10))
        self._customer_notifications()

    def _rejected_deal(self, when):
        """September: a late-night payment to an unknown seller was held, then rejected by an analyst."""
        src, dst, amount = self.w(self.demo), self.w(self.m["quickdeals_ke"]), D("18000")
        if src.balance < amount:
            self.skipped.append(f"{when:%Y-%m-%d} rejected deal {amount}")
            return
        flags = [{"code": "AMOUNT_ANOMALY", "score": 30, "detail": "18000 is >5x the 30-day average 2950.00"},
                 {"code": "ODD_HOUR", "score": 10, "detail": "large transfer at 23:10 local time"}]
        txn = Transaction.objects.create(
            type=Transaction.Type.TRANSFER, sender_wallet=src, receiver_wallet=dst, amount=amount, currency=src.currency,
            description="Online electronics deal - Quick Deals", status=Transaction.Status.PENDING_REVIEW,
            idempotency_key=f"{SEED_KEY}{uuid.uuid4().hex}", fraud_score=40, fraud_flags=flags)
        hold = ledger.post(src, txn, ledger.DEBIT, amount, memo="hold")
        release = ledger.post(src, txn, ledger.CREDIT, amount, memo="hold_release")
        decided = when + timedelta(hours=10)
        Transaction.objects.filter(pk=txn.pk).update(status=Transaction.Status.REJECTED, reviewed_by=self.analyst,
                                                     reviewed_at=decided, created_at=when, updated_at=decided)
        LedgerEntry.objects.filter(pk=hold.pk).update(created_at=when)
        LedgerEntry.objects.filter(pk=release.pk).update(created_at=decided)
        txn.refresh_from_db()
        assessment = self._assess(txn, when, score=40, flags=flags, action="review")
        case = FraudCase.objects.create(transaction=txn, assessment=assessment, kind=FraudCase.Kind.REVIEW,
                                        priority=FraudCase.Priority.MEDIUM, status=FraudCase.Status.REJECTED,
                                        assigned_to=self.analyst, resolved_at=decided)
        review = FraudReview.objects.create(case=case, analyst=self.analyst, decision=FraudReview.Decision.REJECT,
                                            reason="Seller wallet opened two days earlier and linked to buyer complaints.")
        FraudCase.objects.filter(pk=case.pk).update(created_at=when, updated_at=decided)
        FraudReview.objects.filter(pk=review.pk).update(created_at=decided)

    def _customer_notifications(self):
        """Recent wallet notifications for the demo account (the live scenarios add more on top)."""
        wallet = self.w(self.demo)
        recent = Transaction.objects.filter(Q(sender_wallet=wallet) | Q(receiver_wallet=wallet),
                                            type=Transaction.Type.TRANSFER, status=Transaction.Status.COMPLETED,
                                            created_at__gte=self.now - timedelta(days=10)).order_by("created_at")
        for txn in recent:
            sent = txn.sender_wallet_id == wallet.pk
            event = OutboxEvent.objects.create(
                audience=OutboxEvent.Audience.CUSTOMER, user=self.demo,
                event_type="transaction.completed" if sent else "transaction.received",
                payload={"reference": txn.reference, "status": txn.status, "amount": format(txn.amount, ".2f"),
                         "currency": txn.currency, "balance": format(LedgerEntry.objects.get(transaction=txn, wallet=wallet).balance_after, ".2f")})
            OutboxEvent.objects.filter(pk=event.pk).update(created_at=txn.created_at)

    # --- savings ---------------------------------------------------------------------------------------------------

    def _savings_events(self):
        demo = self.demo
        goals = self.goals = {
            "emergency": SavingsGoal.objects.create(user=demo, name="Emergency fund", target_amount=D("150000"),
                                                    target_date=date(2027, 6, 30), priority=0),
            "holiday": SavingsGoal.objects.create(user=demo, name="Mombasa holiday - December", target_amount=D("45000"),
                                                  target_date=date(2026, 12, 18), priority=1),
            "car": SavingsGoal.objects.create(user=demo, name="Car deposit", target_amount=D("350000"),
                                              target_date=date(2027, 12, 31), priority=2),
            "phone": SavingsGoal.objects.create(user=demo, name="New phone", target_amount=D("25000"),
                                                target_date=date(2026, 9, 1), priority=3),
            "gift": SavingsGoal.objects.create(user=demo, name="Wedding gift - Wambui", target_amount=D("20000"),
                                               target_date=date(2027, 2, 14), priority=4),
        }
        SavingsGoal.objects.filter(pk__in=[g.pk for g in goals.values()]).update(created_at=self._dt(date(2026, 5, 27), 19))
        authorized = self._dt(date(2026, 6, 1), 20)
        self.schedules = {
            "emergency": SavingsSchedule.objects.create(user=demo, goal=goals["emergency"], amount=D("6000"), cadence="monthly",
                                                        start_date=date(2026, 6, 26), status="authorized", authorized_at=authorized),
            "holiday": SavingsSchedule.objects.create(user=demo, goal=goals["holiday"], amount=D("1500"), cadence="weekly",
                                                      start_date=date(2026, 6, 5), status="authorized", authorized_at=authorized),
            "car": SavingsSchedule.objects.create(user=demo, goal=goals["car"], amount=D("10000"), cadence="monthly",
                                                  start_date=date(2026, 8, 27), status="paused", authorized_at=authorized),
            "gift": SavingsSchedule.objects.create(user=demo, goal=goals["gift"], amount=D("2000"), cadence="weekly",
                                                   start_date=self.today + timedelta(days=4), status="draft"),
        }
        events = []

        def series(key, first, step, until):
            day = first
            while day < until:
                events.append((self._dt(day, 6, 30), lambda when, k=key, d=day: self._save(k, self.schedules[k].amount, "contribution", when, auto=d)))
                day = step(day)

        monthly = lambda d: date(d.year + (d.month == 12), d.month % 12 + 1, d.day)  # noqa: E731
        series("emergency", date(2026, 6, 26), monthly, self.today)
        series("holiday", date(2026, 6, 5), lambda d: d + timedelta(days=7), self.today)
        series("car", date(2026, 8, 27), monthly, date(2026, 11, 1))  # paused before the November run
        manual = [("emergency", "10000", "contribution", date(2026, 7, 30)), ("holiday", "5000", "contribution", date(2026, 9, 26)),
                  ("phone", "8500", "contribution", date(2026, 6, 27)), ("phone", "8500", "contribution", date(2026, 7, 27)),
                  ("phone", "8500", "contribution", date(2026, 8, 26)), ("phone", "25500", "withdrawal", date(2026, 9, 6)),
                  ("car", "15000", "withdrawal", date(2026, 11, 13)), ("emergency", "3000", "contribution", date(2026, 11, 26))]
        for key, amount, direction, day in manual:
            hour = 9 if direction == "withdrawal" else 20
            events.append((self._dt(day, hour, 5), lambda when, k=key, a=D(amount), d=direction: self._save(k, a, d, when)))
        return events

    def _save(self, key, amount, direction, when, auto=None):
        goal, wallet = self.goals[key], self.w(self.demo)
        contribution = direction == "contribution"
        if contribution and wallet.balance < amount or not contribution and goal.saved_amount < amount:
            self.skipped.append(f"{when:%Y-%m-%d} savings {direction} {key} {amount}")
            return
        entry = ledger.post(wallet, None, ledger.DEBIT if contribution else ledger.CREDIT, amount,
                            memo="savings_contribution" if contribution else "savings_withdrawal")
        goal.saved_amount += amount if contribution else -amount
        goal.save(update_fields=["saved_amount", "updated_at"])
        key_value = f"schedule:{self.schedules[key].pk}:{auto.isoformat()}" if auto else f"{SEED_KEY}{uuid.uuid4().hex}"
        item = SavingsContribution.objects.create(user=self.demo, goal=goal, wallet_ledger_entry=entry, direction=direction,
                                                  amount=amount, idempotency_key=key_value)
        LedgerEntry.objects.filter(pk=entry.pk).update(created_at=when)
        SavingsContribution.objects.filter(pk=item.pk).update(created_at=when)
        if auto:
            SavingsSchedule.objects.filter(pk=self.schedules[key].pk).update(last_run_at=when, last_run_status="completed")

    def _savings(self):
        def next_run(first, step):
            day = first
            while day <= self.today:
                day = step(day)
            return day

        monthly = lambda d: date(d.year + (d.month == 12), d.month % 12 + 1, d.day)  # noqa: E731
        SavingsSchedule.objects.filter(pk=self.schedules["emergency"].pk).update(next_run_date=next_run(date(2026, 6, 26), monthly))
        SavingsSchedule.objects.filter(pk=self.schedules["holiday"].pk).update(next_run_date=next_run(date(2026, 6, 5), lambda d: d + timedelta(days=7)))
        SavingsSchedule.objects.filter(pk=self.schedules["car"].pk).update(next_run_date=next_run(date(2026, 8, 27), monthly))
        SavingsGoal.objects.filter(pk=self.goals["phone"].pk).update(archived_at=self._dt(date(2026, 9, 6), 12))

    # --- insights: run the real recurring analysis, then confirm the obvious ones ---------------------------------

    def _insights(self):
        wallet = self.w(self.demo)
        self.detected = insight_services.detect_recurring_payments(wallet.pk)
        confirm = {"Rent - Kilimani Heights apartment": date(2026, 12, 1), "Safaricom Home Fibre internet": date(2026, 12, 5),
                   "Netflix subscription": date(2026, 12, 12), "Send to Mum - monthly support": date(2026, 12, 28)}
        for item in RecurringPayment.objects.filter(wallet=wallet):
            if item.description in confirm:
                item.status, item.next_due = RecurringPayment.Status.CONFIRMED, confirm[item.description]
                item.save(update_fields=["status", "next_due", "updated_at"])

    def _planning_and_security(self):
        wallet = self.w(self.demo)
        entries = [
            ("income", "Salary - Savannah Analytics", "other", "128000", date(2026, 6, 25), "monthly"),
            ("bill", "Water bill - Nairobi Water", "utilities", "900", date(2026, 7, 10), "monthly"),
            ("bill", "KPLC electricity tokens", "utilities", "2500", date(2026, 12, 8), "monthly"),
            ("income", "Freelance invoice INV-0412 - Brian Otieno", "other", "15000", date(2026, 12, 8), "once"),
            ("bill", "Car insurance renewal - Jubilee", "other", "14500", date(2026, 12, 15), "once"),
            ("bill", "SGR tickets - Mombasa trip", "transport", "7200", date(2026, 12, 16), "once"),
            ("bill", "Niece school fees - Brookside Academy", "education", "12000", date(2027, 1, 6), "once"),
        ]
        for kind, title, category, amount, due, recurrence in entries:
            FinancialCalendarEntry.objects.create(wallet=wallet, kind=kind, title=title, category=category,
                                                  amount=D(amount), due_date=due, recurrence=recurrence)
        # October: the customer froze the wallet after misplacing their phone, then unfroze it.
        frozen = self._dt(date(2026, 10, 18), 21, 12)
        for action, when in (("frozen", frozen), ("unfrozen", frozen + timedelta(hours=14, minutes=3))):
            event = WalletSecurityEvent.objects.create(wallet=wallet, actor=self.demo, action=action)
            WalletSecurityEvent.objects.filter(pk=event.pk).update(created_at=when)
            note = OutboxEvent.objects.create(audience=OutboxEvent.Audience.CUSTOMER, user=self.demo,
                                              event_type="wallet_security_changed", payload={"frozen": action == "frozen"})
            OutboxEvent.objects.filter(pk=note.pk).update(created_at=when)

    # --- live fraud scenarios (real engine) -------------------------------------------------------------------------

    def _live_transfer(self, sender, receiver, nickname, amount, description, *, beneficiary_age=None):
        created = self.now - beneficiary_age if beneficiary_age else self.now
        beneficiary = self._beneficiary(sender, receiver, nickname, created)
        result = wallet_services.transfer(user=sender, beneficiary=beneficiary, amount=D(amount),
                                          description=description, idempotency_key=f"{SEED_KEY}{uuid.uuid4().hex}")
        for wallet in self.wallets.values():
            wallet.refresh_from_db()
        return result.txn

    def _backdate_case(self, txn, when):
        case = FraudCase.objects.get(transaction=txn)
        resolved = when + timedelta(hours=2, minutes=17)
        Transaction.objects.filter(pk=txn.pk).update(created_at=when, reviewed_at=resolved, updated_at=resolved)
        LedgerEntry.objects.filter(transaction=txn, memo="hold").update(created_at=when)
        LedgerEntry.objects.filter(transaction=txn).exclude(memo="hold").update(created_at=resolved)
        RiskAssessment.objects.filter(transaction=txn).update(created_at=when)
        FraudCase.objects.filter(pk=case.pk).update(created_at=when, resolved_at=resolved, updated_at=resolved)
        FraudReview.objects.filter(case=case).update(created_at=resolved)
        AuditLog.objects.filter(Q(transaction=txn) | Q(case=case)).update(created_at=when)

    def _live_fraud_scenarios(self):
        c, m, results = self.c, self.m, []
        mule = c["fastcash_agent"]

        # Resolved earlier this week: one approved, one rejected by the second analyst.
        for key, receiver, nickname, amount, description, decision, reason, days in (
            ("lucy_achieng", c["landlord_mutua"], "New landlord - Mutua", "30000", "Rent deposit - new flat", "approve",
             "Customer confirmed the new landlord by phone; lease agreement seen.", 4),
            ("james_kariuki", mule, "FastCash loans", "21000", "Loan processing fee", "reject",
             "Recipient wallet linked to an advance-fee loan scam reported by other customers.", 2),
        ):
            txn = self._live_transfer(c[key], receiver, nickname, amount, description)
            case = FraudCase.objects.filter(transaction=txn).first()
            if case and case.kind == FraudCase.Kind.REVIEW:
                fraud_services.review_case(case_id=case.pk, analyst=self.analyst, decision=decision, reason=reason)
                self._backdate_case(txn, self.now - timedelta(days=days, hours=5))
            results.append((key, txn))

        # Open right now for the analyst queue.
        results.append(("kevin_mwangi", self._live_transfer(c["kevin_mwangi"], mule, "FastCash loans", "52000",
                                                            "Loan processing fee")))
        results.append(("peter_kamau", self._live_transfer(c["peter_kamau"], c["samuel_kamau"], "Brother - Samuel", "15000",
                                                           "School fees support", beneficiary_age=timedelta(days=60))))
        for _ in range(5):
            self._live_transfer(c["faith_njeri"], mule, "FastCash", "2500", "Loan repayment")
        results.append(("faith_njeri", self._live_transfer(c["faith_njeri"], mule, "FastCash", "24000", "Loan top-up")))

        # The demo customer's own transfer to a brand-new payee, held for review (assigned to the other analyst).
        demo_txn = self._live_transfer(self.demo, m["autoland_motors"], "Autoland Motors", "25000",
                                       "Car booking deposit - Autoland Motors")
        FraudCase.objects.filter(transaction=demo_txn).update(assigned_to=self.analyst)
        results.append((self.demo.username, demo_txn))
        self.live = results

    # --- summary -------------------------------------------------------------------------------------------------

    def _report(self):
        wallet = Wallet.objects.get(user=self.demo)
        out = self.stdout.write
        out(self.style.SUCCESS(f"Seeded demo data for {self.demo.username} ({self.demo.get_full_name()})"))
        out(f"  wallet {wallet.account_number}: balance KES {wallet.balance:,.2f}")
        txns = Transaction.objects.filter(Q(sender_wallet=wallet) | Q(receiver_wallet=wallet))
        out(f"  transactions: {txns.count()}  |  M-Pesa payments: {MpesaPayment.objects.filter(user=self.demo).count()}")
        for goal in SavingsGoal.objects.filter(user=self.demo).order_by("priority"):
            state = " (archived)" if goal.archived_at else ""
            out(f"  goal {goal.name}: {goal.saved_amount:,.0f} / {goal.target_amount:,.0f}{state}")
        out(f"  recurring analysis: {self.detected} found -> "
            + ", ".join(f"{r.description} [{r.status}]" for r in RecurringPayment.objects.filter(wallet=wallet)))
        out("  live fraud scenarios:")
        for who, txn in self.live:
            txn.refresh_from_db()
            case = FraudCase.objects.filter(transaction=txn).first()
            flags = ",".join(f["code"] for f in txn.fraud_flags) or "-"
            out(f"    {who:<14} KES {txn.amount:>9,.0f}  score {txn.fraud_score:>3}  {txn.status:<15} "
                f"{flags:<32} case: {f'{case.reference} {case.kind}/{case.status}' if case else '-'}")
        if self.skipped:
            out(self.style.WARNING(f"  skipped {len(self.skipped)} item(s) for lack of funds: {self.skipped[:5]}"))
        out(f"  logins (password {self.password}): {self.demo.username}, analyst_otieno, demo_recipient, kevin_mwangi, ...")
