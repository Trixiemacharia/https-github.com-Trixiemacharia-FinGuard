from django.conf import settings


# Kept server-side. Only the selected safe sentence is returned to a customer.
SAFE_REASONS = {
    "SINGLE_LIMIT": "This transfer is over the single-transfer limit.",
    "DAILY_LIMIT": "This transfer would exceed your daily transfer limit.",
    "NEW_BENEFICIARY": "This recipient is new to you.",
    "AMOUNT_ANOMALY": "This amount is unusual for your recent activity.",
    "DRAIN_WALLET": "This transfer would use most of your available balance.",
    "VELOCITY": "There have been several transfer attempts in a short time.",
    "RECENT_REJECTIONS": "Several recent transfer attempts could not be completed.",
    "ODD_HOUR": "This transfer is being made at an unusual time.",
    "NEW_WALLET": "This account is new.",
    "MULE_FAN_IN": "The recipient account has unusual incoming activity.",
}

REASON_PRIORITY = (
    "SINGLE_LIMIT", "DAILY_LIMIT", "NEW_BENEFICIARY", "AMOUNT_ANOMALY", "DRAIN_WALLET",
    "VELOCITY", "RECENT_REJECTIONS", "ODD_HOUR", "NEW_WALLET", "MULE_FAN_IN",
)


def _reason(txn):
    codes = {flag.get("code") for flag in (txn.fraud_flags or []) if isinstance(flag, dict)}
    return next((SAFE_REASONS[code] for code in REASON_PRIORITY if code in codes), "We stopped this transfer to help protect your account.")


def customer_notice(txn):
    """Build a customer-safe message; never return internal scores, flags, or rule identifiers."""
    status = txn.status
    if status == "pending_review":
        amount = format(txn.amount, ".2f")
        return {
            "title": "We paused this transfer to protect you",
            "reason": _reason(txn),
            "detail": f"KSh {amount} is set aside from your available balance. The recipient has not received it.",
            "status": "pending_review",
            "status_label": "Pending review",
            "held_amount": amount,
            "money_moved": False,
        }
    if status == "rejected":
        if txn.reviewed_at:
            return {
                "title": "Transfer rejected after review",
                "reason": _reason(txn),
                "detail": "The held amount has been returned to your available balance. Nothing was sent to the recipient.",
                "status": "rejected",
                "status_label": "Rejected",
                "held_amount": "0.00",
                "money_moved": False,
            }
        notice = {
            "title": "This transfer was stopped",
            "reason": _reason(txn),
            "detail": "No money moved from your wallet.",
            "status": "rejected",
            "status_label": "Stopped",
            "money_moved": False,
            "actions": ["secure_wallet", "contact_support"],
            "support": {
                "email": settings.SUPPORT_EMAIL,
                "phone": settings.SUPPORT_PHONE,
            },
        }
        return notice
    if status == "completed" and txn.reviewed_at:
        return {
            "title": "Transfer approved",
            "reason": "Your transfer passed review and was sent to the recipient.",
            "detail": "Your available balance and transaction history are up to date.",
            "status": "completed",
            "status_label": "Completed",
            "money_moved": True,
        }
    return None
