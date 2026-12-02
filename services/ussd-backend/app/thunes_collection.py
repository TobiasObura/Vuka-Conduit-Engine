"""
Thunes Accept API v1 -- Tier 2 collection (HOST_TO_HOST mode pushes a USSD/STK
prompt to the sender's phone; no smartphone needed).

Documented endpoints (docs.thunes.com/accept/v1):
  POST {base}/v1/payment/payment-orders                 -- create
  GET  {base}/v1/payment/payment-orders/{id|externalId} -- authoritative status
Auth is HTTP Basic. {base} is the account-specific host issued at onboarding
(THUNES_ACCEPT_BASE_URL) -- no hard-coded default.

IMPORTANT -- callbacks are a PING. Thunes documents that the notification
carries no transaction information ("there's been an update on it"), so the
callback handler must always re-read the payment order via
get_payment_order(). That is also what makes the callback unforgeable in
effect: the posted body is never trusted.

OPEN ITEMS FOR ONBOARDING:
  - Create-order body: the documented required fields are type, requested,
    merchant_id, external_id, payment_page_id, integration_mode,
    merchant_urls.notification_url and payment_information (HOST_TO_HOST).
    The exact values for a mobile-wallet order (type/requested shape,
    payment_page_id) are not public -- fill from the account's API docs.
  - Payment-order status enumeration: docs show Authorized/AUTHORIZING and
    "Charged"; terminal names below are matched case-insensitively and
    should be confirmed.
"""
import logging
import os

import requests

from . import config

logger = logging.getLogger("vuka.thunes_collection")

SUCCESS = "success"
FAILURE = "failure"
IN_FLIGHT = "in_flight"

_SUCCESS_STATES = {"CHARGED", "SETTLED", "CAPTURED", "COMPLETED", "PAID"}
_FAILURE_STATES = {"FAILED", "DECLINED", "REJECTED", "CANCELLED", "CANCELED", "EXPIRED", "REFUSED"}


def _auth():
    return (config.THUNES_API_KEY, config.THUNES_API_SECRET)


def classify_status(status: str) -> str:
    s = (status or "").upper()
    if s in _SUCCESS_STATES:
        return SUCCESS
    if s in _FAILURE_STATES:
        return FAILURE
    return IN_FLIGHT


def trigger_collection(tx_id: str, phone_number: str, amount: float, currency: str,
                         carrier: str = None) -> dict:
    if not config.THUNES_ACCEPT_CONFIGURED:
        logger.info(
            "thunes_collection: SIMULATED collection tx=%s amount=%s %s carrier=%s",
            tx_id, amount, currency, carrier,
        )
        return {
            "status": "confirmed",
            "method": "simulated",
            "reference": f"SIM-THUNES-ACCEPT-{tx_id[:8]}",
            "simulated": True,
        }

    try:
        resp = requests.post(
            f"{config.THUNES_ACCEPT_BASE_URL}/v1/payment/payment-orders",
            auth=_auth(),
            json={
                "merchant_id": config.THUNES_MERCHANT_ID,
                "external_id": tx_id,
                "integration_mode": "HOST_TO_HOST",
                "payment_page_id": os.environ.get("THUNES_PAYMENT_PAGE_ID"),
                # TODO(onboarding): confirm `type` / `requested` shape for mobile wallets.
                "type": "PAYMENT",
                "requested": {"amount": amount, "currency": currency},
                "payment_information": {"msisdn": phone_number},
                "merchant_urls": {"notification_url": config.THUNES_COLLECTION_CALLBACK_URL},
            },
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        return {
            "status": "pending",  # resolved via the callback ping -> get_payment_order()
            "method": "thunes_accept",
            "reference": str(data.get("id") or tx_id),
            "simulated": False,
        }
    except (requests.RequestException, ValueError):
        logger.exception("thunes_collection: payment-order request failed for tx %s", tx_id)
        return {"status": "failed", "method": "thunes_accept", "reference": None, "simulated": False}


def get_payment_order(order_ref: str) -> dict:
    """Authoritative status read. order_ref is the Thunes id or our external_id.
    Returns {"ok": bool, "outcome": ..., "external_id": ..., "amount": ..., "currency": ...}."""
    if not config.THUNES_ACCEPT_CONFIGURED or not order_ref:
        return {"ok": False}
    try:
        resp = requests.get(
            f"{config.THUNES_ACCEPT_BASE_URL}/v1/payment/payment-orders/{order_ref}",
            auth=_auth(),
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        requested = data.get("requested") or {}
        return {
            "ok": True,
            "outcome": classify_status(data.get("status")),
            "status": data.get("status"),
            "external_id": data.get("external_id"),
            "amount": requested.get("amount"),
            "currency": requested.get("currency"),
        }
    except (requests.RequestException, ValueError):
        logger.exception("thunes_collection: payment-order lookup failed for %s", order_ref)
        return {"ok": False}
