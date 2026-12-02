"""
Thunes Money Transfer API v2 -- primary payout rail for all corridors.

Documented flow (docs.thunes.com/money-transfer/v2):
  1. POST {base}/quotations                      -- fees + FX for the payout
  2. POST {base}/quotations/{id}/transactions    -- beneficiary/sender details
  3. POST {base}/transactions/{id}/confirm       -- dispatch through Thunes' network
  4. GET  {base}/transactions/{id}               -- authoritative status
Auth is HTTP Basic (API key = username, API secret = password). {base} is the
account-specific host Thunes issues at onboarding + /v2/money-transfer, set as
THUNES_API_BASE_URL -- there is deliberately no hard-coded default host.

Callbacks: Thunes POSTs the transaction object to callback_url on status
changes, but documents NO signature on that request. So the callback handler
(main.py) never trusts the posted status -- it treats the callback as a
signal and re-reads the transaction via get_transaction_status() using our
own credentials. A forged callback can therefore at most trigger a harmless
status lookup.

Status classes (status_class / status_class_message): 7 = COMPLETED is the
only success. CANCELLED (4) is documented; REJECTED, REVERSED and DECLINED
are matched by message prefix (e.g. "DECLINED-INVALID-BENEFICIARY-DETAILS").
Confirm the full class enumeration with Thunes during onboarding.

OPEN ITEMS FOR ONBOARDING (cannot be verified without an account):
  - Required sender/beneficiary fields vary per payer
    (required_sending_entity_fields / required_receiving_entity_fields).
    Vuka's USSD flow does not collect the SENDER's name today; C2C payers
    commonly require sender firstname/lastname. Check per payer.
  - Payer IDs per corridor: THUNES_PAYER_ID_<CORRIDOR> (legacy
    THUNES_SERVICE_ID_<CORRIDOR> is still read).
"""
import logging
import os

import requests

from . import config

logger = logging.getLogger("vuka.thunes")

SUCCESS = "success"
FAILURE = "failure"
IN_FLIGHT = "in_flight"

_FAILURE_PREFIXES = ("DECLINED", "REJECTED", "CANCELLED", "REVERSED")


def _auth():
    return (config.THUNES_API_KEY, config.THUNES_API_SECRET)


def payer_id_for(corridor: str):
    meta = config.CORRIDORS.get(corridor, {})
    return (
        os.environ.get(f"THUNES_PAYER_ID_{corridor}")
        or os.environ.get(meta.get("thunes_service_id_env", ""), "")
        or config.THUNES_PAYER_ID
        or None
    )


def classify_status(tx: dict) -> str:
    """Maps a Thunes transaction object to success / failure / in_flight."""
    status_class = str(tx.get("status_class") or "")
    message = (tx.get("status_class_message") or tx.get("status_message") or "").upper()
    if status_class == "7" or message.startswith("COMPLETED"):
        return SUCCESS
    if status_class in ("3", "4", "8", "9") or message.startswith(_FAILURE_PREFIXES):
        return FAILURE
    return IN_FLIGHT


def _split_name(full_name: str) -> tuple:
    parts = (full_name or "").strip().split()
    if not parts:
        return "", ""
    if len(parts) == 1:
        return parts[0], parts[0]
    return " ".join(parts[:-1]), parts[-1]


def dispatch_payout(tx_id: str, corridor: str, recipient_phone: str, recipient_name: str,
                     payout_amount: float, payout_currency: str, sender_phone: str = None,
                     origin_corridor: str = None) -> dict:
    if not config.THUNES_CONFIGURED:
        logger.info(
            "thunes: SIMULATED payout dispatch tx=%s corridor=%s amount=%s %s",
            tx_id, corridor, payout_amount, payout_currency,
        )
        return {
            "status": "confirmed",
            "method": "simulated",
            "reference": f"SIM-THUNES-{tx_id[:8]}",
            "simulated": True,
        }

    payer_id = payer_id_for(corridor)
    if not payer_id:
        logger.error("thunes: no payer id configured for corridor %s (THUNES_PAYER_ID_%s)", corridor, corridor)
        return {"status": "failed", "method": "thunes", "reference": None, "simulated": False,
                 "error": f"missing THUNES_PAYER_ID_{corridor}"}

    base = config.THUNES_API_BASE_URL
    dest_iso3 = config.CORRIDORS[corridor]["iso3"]
    origin_iso3 = config.CORRIDORS.get(origin_corridor or "", {}).get("iso3")
    first, last = _split_name(recipient_name)

    try:
        quotation = requests.post(
            f"{base}/quotations",
            auth=_auth(),
            json={
                "external_id": tx_id,
                "payer_id": int(payer_id),
                # Recipient-gets-full-amount: pin the DESTINATION amount; Thunes
                # works out the source amount debited from Vuka's account.
                "mode": "DESTINATION_AMOUNT",
                "transaction_type": "C2C",
                "source": {"currency": config.THUNES_SOURCE_CURRENCY, "country_iso_code": origin_iso3},
                "destination": {"amount": payout_amount, "currency": payout_currency},
            },
            timeout=15,
        )
        quotation.raise_for_status()
        quotation = quotation.json()

        sender = {"msisdn": sender_phone}
        if origin_iso3:
            sender["country_iso_code"] = origin_iso3
        created = requests.post(
            f"{base}/quotations/{quotation['id']}/transactions",
            auth=_auth(),
            json={
                "external_id": tx_id,
                "credit_party_identifier": {"msisdn": recipient_phone},
                "beneficiary": {
                    "firstname": first, "lastname": last,
                    "msisdn": recipient_phone, "country_iso_code": dest_iso3,
                },
                "sender": sender,
                "purpose_of_remittance": config.THUNES_PURPOSE_OF_REMITTANCE,
                "callback_url": config.THUNES_CALLBACK_URL,
            },
            timeout=15,
        )
        created.raise_for_status()
        created = created.json()

        confirmed = requests.post(f"{base}/transactions/{created['id']}/confirm", auth=_auth(), timeout=15)
        confirmed.raise_for_status()
        return {
            "status": "pending",  # resolved by the callback -> get_transaction_status() check
            "method": "thunes",
            "reference": str(created["id"]),
            "simulated": False,
        }
    except (requests.RequestException, KeyError, ValueError):
        logger.exception("thunes: payout dispatch failed for tx %s", tx_id)
        return {"status": "failed", "method": "thunes", "reference": None, "simulated": False}


def get_transaction_status(thunes_id: str = None, external_id: str = None) -> dict:
    """Authoritative read from Thunes. Returns {"ok": bool, "outcome": SUCCESS/FAILURE/IN_FLIGHT,
    "external_id": ..., "id": ...}. ok=False on any error -- callers must then do nothing."""
    if not config.THUNES_CONFIGURED:
        return {"ok": False}
    if thunes_id:
        url = f"{config.THUNES_API_BASE_URL}/transactions/{thunes_id}"
    elif external_id:
        url = f"{config.THUNES_API_BASE_URL}/transactions/ext-{external_id}"
    else:
        return {"ok": False}
    try:
        resp = requests.get(url, auth=_auth(), timeout=15)
        resp.raise_for_status()
        data = resp.json()
        return {
            "ok": True,
            "outcome": classify_status(data),
            "external_id": data.get("external_id"),
            "id": str(data.get("id")) if data.get("id") is not None else None,
            "status_message": data.get("status_message"),
        }
    except (requests.RequestException, ValueError):
        logger.exception("thunes: status lookup failed (id=%s external_id=%s)", thunes_id, external_id)
        return {"ok": False}


def fetch_thunes_usdc_balance() -> dict:
    """Thunes x Circle USDC treasury balance (convert-on-payout model), activated by
    THUNES_USDC_MODE=true + THUNES_ACCOUNT_ID. Path per ARCHITECTURE.md -- confirm the
    balances endpoint against your account's API docs during onboarding."""
    if not (config.THUNES_USDC_MODE and config.THUNES_ACCOUNT_ID and config.THUNES_CONFIGURED):
        return {"available": False, "balance": None, "simulated": True}
    try:
        resp = requests.get(
            f"{config.THUNES_API_BASE_URL}/account/accounts/{config.THUNES_ACCOUNT_ID}/balances/available",
            auth=_auth(),
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        return {"available": True, "balance": data.get("balance"), "currency": "USDC", "simulated": False}
    except (requests.RequestException, ValueError):
        logger.exception("thunes: USDC balance fetch failed")
        return {"available": False, "balance": None, "simulated": False, "error": True}
