"""YooKassa SDK integration with bounded network waits."""

from functools import partial

from yookassa import Payment as SdkPayment
from yookassa.client import ApiClient


class _BoundedClient(ApiClient):
    def get_session(self):
        session = super().get_session()
        adapter = session.get_adapter("https://")
        adapter.max_retries = adapter.max_retries.new(
            respect_retry_after_header=False, backoff_max=5,
        )
        session.request = partial(session.request, timeout=(3.05, 8))
        return session


class Payment(SdkPayment):
    def __init__(self):
        self.client = _BoundedClient()


def get_verified_payment_details(payment, expected_id):
    """Use only the authenticated provider response, never the webhook body."""
    if not payment or getattr(payment, "status", None) != "succeeded":
        return None
    provider_id = getattr(payment, "id", None)
    if provider_id != expected_id:
        return None
    amount = getattr(payment, "amount", None)
    if str(getattr(amount, "currency", "") or "").upper() != "RUB":
        return None
    return getattr(amount, "value", None)
