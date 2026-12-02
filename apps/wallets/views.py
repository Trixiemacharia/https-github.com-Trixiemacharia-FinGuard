from django.db import transaction
from django.db.models import Q
from django.utils.dateparse import parse_date
from rest_framework import generics
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from apps.users.models import wallet_access_allowed
from apps.fraud.events import emit
from apps.fraud.models import OutboxEvent
from .customer_messaging import customer_notice

from . import services
from .models import Beneficiary, Transaction, Wallet, WalletSecurityEvent
from .serializers import (
    BeneficiarySerializer, BeneficiaryUpdateSerializer, TransactionSerializer, TransferSerializer, WalletSerializer,
)
from .throttles import BeneficiaryThrottle, TransferThrottle


def visible_transactions(wallet):
    """Senders see every attempt; receivers only see money that actually arrived."""
    return Transaction.objects.filter(
        Q(sender_wallet=wallet) | Q(receiver_wallet=wallet, status=Transaction.Status.COMPLETED)
    ).select_related("sender_wallet__user", "receiver_wallet__user")


class WalletView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if not wallet_access_allowed(request.user):
            return Response({"detail": "Complete onboarding and receive account approval before using your wallet.", "code": "onboarding_required"}, status=403)
        return Response(WalletSerializer(services.ensure_wallet(request.user)).data)


class WalletSecurityView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if not wallet_access_allowed(request.user):
            return Response({"detail": "Complete onboarding and receive account approval first.", "code": "onboarding_required"}, status=403)
        wallet = services.ensure_wallet(request.user)
        events = wallet.security_events.filter(actor=request.user)[:20]
        return Response({
            "is_frozen": wallet.is_frozen,
            "events": [{"action": event.action, "created_at": event.created_at} for event in events],
        })

    def post(self, request):
        if not wallet_access_allowed(request.user):
            return Response({"detail": "Complete onboarding and receive account approval first.", "code": "onboarding_required"}, status=403)
        frozen = request.data.get("frozen")
        if not isinstance(frozen, bool):
            return Response({"frozen": ["Provide true to freeze or false to unfreeze."]}, status=400)
        with transaction.atomic():
            wallet = services.ensure_wallet(request.user)
            wallet = Wallet.objects.select_for_update().get(pk=wallet.pk)
            if wallet.is_frozen != frozen:
                wallet.is_frozen = frozen
                wallet.save(update_fields=["is_frozen", "updated_at"])
                WalletSecurityEvent.objects.create(
                    wallet=wallet, actor=request.user,
                    action=WalletSecurityEvent.Action.FROZEN if frozen else WalletSecurityEvent.Action.UNFROZEN,
                )
                emit(
                    audience=OutboxEvent.Audience.CUSTOMER,
                    user_id=request.user.pk,
                    event_type="wallet_security_changed",
                    payload={"is_frozen": frozen, "detail": "Wallet frozen." if frozen else "Wallet unfrozen."},
                )
        return Response({"is_frozen": wallet.is_frozen, "detail": "Wallet frozen." if frozen else "Wallet unfrozen."})


class BeneficiaryListCreateView(generics.ListCreateAPIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [BeneficiaryThrottle]

    def get_queryset(self):
        if not wallet_access_allowed(self.request.user):
            raise PermissionDenied("Complete onboarding and receive account approval before accessing beneficiaries.")
        return Beneficiary.objects.filter(owner=self.request.user).select_related("wallet__user")

    def get_serializer_class(self):
        return BeneficiarySerializer


class BeneficiaryDetailView(generics.RetrieveUpdateDestroyAPIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [BeneficiaryThrottle]
    http_method_names = ["get", "patch", "delete", "head", "options"]

    def get_queryset(self):
        if not wallet_access_allowed(self.request.user):
            raise PermissionDenied("Complete onboarding and receive account approval before accessing beneficiaries.")
        return Beneficiary.objects.filter(owner=self.request.user).select_related("wallet__user")

    def get_serializer_class(self):
        return BeneficiaryUpdateSerializer if self.request.method == "PATCH" else BeneficiarySerializer


class TransferView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [TransferThrottle]

    def post(self, request):
        if not wallet_access_allowed(request.user):
            return Response({"detail": "Complete onboarding and receive account approval before sending money.", "code": "onboarding_required"}, status=403)
        key = request.headers.get("Idempotency-Key", "").strip()
        if not key or len(key) > 64:
            return Response(
                {"detail": "A valid Idempotency-Key header (max 64 characters) is required.", "code": "idempotency_key_required"},
                status=400,
            )
        serializer = TransferSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        try:
            result = services.transfer(
                user=request.user, beneficiary=data["beneficiary"], amount=data["amount"],
                description=data["description"], idempotency_key=key,
            )
        except services.TransferError as exc:
            return Response({"detail": exc.detail, "code": exc.code}, status=exc.status_code)

        txn = result.txn
        if txn.status == Transaction.Status.REJECTED:
            notice = customer_notice(txn)
            if services.is_limit_breach(txn):
                code, detail = "limit_exceeded", "This transfer exceeds your transaction limits."
            else:  # never reveal which rule fired
                code = "transfer_blocked"
                detail = notice["detail"]
            return Response({"detail": detail, "code": code, "reference": txn.reference,
                             "customer_notice": notice}, status=403)

        wallet = Wallet.objects.get(user=request.user)
        body = {
            "transaction": TransactionSerializer(txn, context={"wallet": wallet}).data,
            "balance": format(wallet.balance, ".2f"),
        }
        if txn.status == Transaction.Status.PENDING_REVIEW:
            notice = customer_notice(txn)
            body["detail"] = notice["detail"]
            body["customer_notice"] = notice
            http_status = 202
        else:
            http_status = 200 if result.replayed else 201
        response = Response(body, status=http_status)
        if result.replayed:
            response["Idempotent-Replayed"] = "true"
        return response


class TransactionPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100


class _WalletScopedMixin:
    permission_classes = [IsAuthenticated]
    serializer_class = TransactionSerializer

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not wallet_access_allowed(request.user):
            raise PermissionDenied("Complete onboarding and receive account approval before accessing transactions.")

    def get_wallet(self):
        if not hasattr(self, "_wallet"):
            self._wallet = services.ensure_wallet(self.request.user)
        return self._wallet

    def get_serializer_context(self):
        return {**super().get_serializer_context(), "wallet": self.get_wallet()}


class TransactionListView(_WalletScopedMixin, generics.ListAPIView):
    """GET /transactions/?direction=sent|received&status=&type=&from=YYYY-MM-DD&to=YYYY-MM-DD"""

    pagination_class = TransactionPagination

    def get_queryset(self):
        wallet = self.get_wallet()
        params = self.request.query_params
        qs = visible_transactions(wallet)

        direction = params.get("direction")
        if direction == "sent":
            qs = qs.filter(sender_wallet=wallet)
        elif direction == "received":
            qs = qs.filter(receiver_wallet=wallet)
        elif direction:
            raise ValidationError({"direction": "Use 'sent' or 'received'."})

        for param in ("status", "type"):
            if params.get(param):
                qs = qs.filter(**{param: params[param]})

        for param, lookup in (("from", "created_at__date__gte"), ("to", "created_at__date__lte")):
            if params.get(param):
                try:
                    day = parse_date(params[param])
                except ValueError:
                    day = None
                if day is None:
                    raise ValidationError({param: "Invalid date. Use YYYY-MM-DD."})
                qs = qs.filter(**{lookup: day})
        return qs


class TransactionDetailView(_WalletScopedMixin, generics.RetrieveAPIView):
    def get_queryset(self):
        return visible_transactions(self.get_wallet())  # others' transactions -> 404
