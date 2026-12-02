"""
Money-movement safety tests: every way a payout or collection can be
triggered must be verified and must act at most once.
"""
import hashlib
import hmac
import json

from app import config, ledger, network_profiles, thunes_collection, thunes_payout, ussd_router
from tests.conftest import KE_MERCHANT, KE_TO_TZ

SENDER = "+254700000001"
SAFARICOM = "63902"
MTN_UGANDA = "64101"


# --------------------------------------------------------------------------
# Baseline
# --------------------------------------------------------------------------
def test_simulated_transfer_completes_and_reserves_float_once(env):
    before = env.float("TANZANIA")
    resp = env.dial(SENDER, SAFARICOM, KE_TO_TZ)
    assert "Transaction complete" in resp
    tx = env.last_tx()
    assert tx["status"] == ledger.STATUS_COMPLETE
    assert tx["collection_method"] == "simulated"
    assert env.float("TANZANIA") == before - 100000


def test_network_codes_from_africas_talking_are_recognised():
    assert network_profiles.lookup("63902")["carrier"] == "Safaricom"
    assert network_profiles.lookup("64101")["corridor"] == "UGANDA"
    assert network_profiles.lookup("99999")["carrier"] == "Safaricom"
    assert network_profiles.lookup("00000")["carrier"] == "unknown"


def test_ugandan_sender_is_quoted_in_ugx(env):
    env.dial("+256700000001", MTN_UGANDA, ["1", "1", "1", "254700000002", "John", "1000", "1"])
    tx = env.last_tx()
    assert tx["send_currency"] == "UGX" and tx["corridor"] == "KENYA"


# --------------------------------------------------------------------------
# The original exploit: forged / replayed "paid" callbacks
# --------------------------------------------------------------------------
def test_forged_thunes_collection_callbacks_cannot_trigger_payouts(env):
    env.dial(SENDER, SAFARICOM, KE_TO_TZ)
    tx = env.last_tx()
    after_real = env.float("TANZANIA")
    for _ in range(3):
        r = env.client.post("/ussd/webhook/thunes-collection-callback",
                            json={"external_id": tx["id"], "status": "Settled"})
        assert r.status_code == 200
    assert env.float("TANZANIA") == after_real


def test_complete_transfer_is_idempotent(env):
    env.dial(SENDER, SAFARICOM, KE_TO_TZ)
    tx = env.last_tx()
    after_real = env.float("TANZANIA")
    ussd_router.complete_transfer(tx["id"])
    ussd_router.complete_transfer(tx["id"])
    assert env.float("TANZANIA") == after_real


def _pending_thunes_accept(env, monkeypatch):
    """A Ugandan (MTN) sender with Thunes Accept 'configured' -> collection pending."""
    monkeypatch.setattr(config, "THUNES_ACCEPT_CONFIGURED", True)
    monkeypatch.setattr(thunes_collection, "trigger_collection",
                        lambda tx_id, *a, **k: {"status": "pending", "method": "thunes_accept",
                                                "reference": f"ORD-{tx_id[:6]}", "simulated": False})
    resp = env.dial("+256700000001", MTN_UGANDA, ["1", "1", "1", "254700000002", "John", "1000", "1"])
    assert "complete the payment prompt" in resp
    tx = env.last_tx()
    assert tx["collection_status"] == "pending"
    return tx


def test_thunes_accept_ping_uses_authoritative_status(env, monkeypatch):
    tx = _pending_thunes_accept(env, monkeypatch)
    kenya_before = env.float("KENYA")

    # Ping claims "Settled" but Thunes says still authorizing -> nothing happens
    monkeypatch.setattr(thunes_collection, "get_payment_order",
                        lambda ref: {"ok": True, "outcome": thunes_collection.IN_FLIGHT, "external_id": tx["id"]})
    env.client.post("/ussd/webhook/thunes-collection-callback", json={"external_id": tx["id"], "status": "Settled"})
    assert env.last_tx()["collection_status"] == "pending"
    assert env.float("KENYA") == kenya_before

    # Thunes says charged -> completes exactly once, even with replays
    monkeypatch.setattr(thunes_collection, "get_payment_order",
                        lambda ref: {"ok": True, "outcome": thunes_collection.SUCCESS,
                                     "external_id": tx["id"], "amount": tx["send_amount"]})
    for _ in range(3):
        env.client.post("/ussd/webhook/thunes-collection-callback", json={})  # bare ping
    assert env.last_tx()["status"] == ledger.STATUS_COMPLETE
    assert env.float("KENYA") == kenya_before - 1000


def test_thunes_accept_underpayment_is_not_completed(env, monkeypatch):
    tx = _pending_thunes_accept(env, monkeypatch)
    monkeypatch.setattr(thunes_collection, "get_payment_order",
                        lambda ref: {"ok": True, "outcome": thunes_collection.SUCCESS,
                                     "external_id": tx["id"], "amount": 1})
    env.client.post("/ussd/webhook/thunes-collection-callback", json={"external_id": tx["id"]})
    assert env.last_tx()["collection_status"] == "pending"


# --------------------------------------------------------------------------
# Signed callbacks (Onafriq / MoMo / bank partner)
# --------------------------------------------------------------------------
def _pending_onafriq(env, monkeypatch):
    from app import onafriq_collection
    monkeypatch.setattr(onafriq_collection, "trigger_collection",
                        lambda tx_id, *a, **k: {"status": "pending", "method": "onafriq",
                                                "reference": "ONQ-1", "simulated": False})
    env.dial("+256700000001", MTN_UGANDA, ["1", "1", "1", "254700000002", "John", "1000", "1"])
    return env.last_tx()


def _sign(secret, body):
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def test_onafriq_callback_rejected_without_secret_or_bad_signature(env, monkeypatch):
    tx = _pending_onafriq(env, monkeypatch)
    body = json.dumps({"external_id": tx["id"], "status": "SUCCESSFUL"}).encode()

    monkeypatch.setattr(config, "ONAFRIQ_WEBHOOK_SECRET", None)
    r = env.client.post("/ussd/webhook/onafriq-callback", data=body, content_type="application/json")
    assert r.status_code == 401

    monkeypatch.setattr(config, "ONAFRIQ_WEBHOOK_SECRET", "s3cret")
    r = env.client.post("/ussd/webhook/onafriq-callback", data=body, content_type="application/json",
                        headers={"X-Vuka-Webhook-Signature": _sign("wrong", body)})
    assert r.status_code == 401
    assert env.last_tx()["collection_status"] == "pending"


def test_onafriq_signed_callback_completes_once(env, monkeypatch):
    tx = _pending_onafriq(env, monkeypatch)
    monkeypatch.setattr(config, "ONAFRIQ_WEBHOOK_SECRET", "s3cret")
    kenya_before = env.float("KENYA")
    body = json.dumps({"external_id": tx["id"], "status": "SUCCESSFUL"}).encode()
    for _ in range(3):
        r = env.client.post("/ussd/webhook/onafriq-callback", data=body, content_type="application/json",
                            headers={"X-Vuka-Webhook-Signature": _sign("s3cret", body)})
        assert r.status_code == 200
    assert env.last_tx()["status"] == ledger.STATUS_COMPLETE
    assert env.float("KENYA") == kenya_before - 1000


def test_bank_callback_requires_valid_signature(env):
    env.dial(SENDER, SAFARICOM, KE_TO_TZ)
    tx = env.last_tx()
    r = env.client.post("/ussd/webhook/bank-callback", json={"transaction_id": tx["id"], "status": "failed"},
                        headers={"X-Vuka-Bank-Partner": "TANZANIA", "X-Vuka-Signature": "00"})
    assert r.status_code == 401


# --------------------------------------------------------------------------
# Thunes payout callbacks
# --------------------------------------------------------------------------
def _pending_thunes_payout(env, monkeypatch):
    monkeypatch.setattr(config, "THUNES_CONFIGURED", True)
    monkeypatch.setattr(thunes_payout, "dispatch_payout",
                        lambda *a, **k: {"status": "pending", "method": "thunes",
                                         "reference": "77", "simulated": False})
    env.dial(SENDER, SAFARICOM, KE_TO_TZ)
    tx = env.last_tx()
    assert tx["status"] == ledger.STATUS_DISPATCHING_PAYOUT and tx["payout_status"] == "pending"
    return tx


def test_thunes_payout_callback_ignores_posted_status(env, monkeypatch):
    tx = _pending_thunes_payout(env, monkeypatch)
    monkeypatch.setattr(thunes_payout, "get_transaction_status", lambda **k: {"ok": False})
    env.client.post("/ussd/webhook/thunes-callback", json={"external_id": tx["id"], "status_class": "7"})
    assert env.last_tx()["payout_status"] == "pending"


def test_thunes_payout_failure_releases_float_exactly_once(env, monkeypatch):
    tx = _pending_thunes_payout(env, monkeypatch)
    reserved = env.float("TANZANIA")
    monkeypatch.setattr(thunes_payout, "get_transaction_status",
                        lambda **k: {"ok": True, "outcome": thunes_payout.FAILURE, "external_id": tx["id"]})
    for _ in range(3):
        env.client.post("/ussd/webhook/thunes-callback", json={"external_id": tx["id"]})
    assert env.last_tx()["status"] == ledger.STATUS_FAILED
    assert env.float("TANZANIA") == reserved + 100000


def test_thunes_status_classification():
    assert thunes_payout.classify_status({"status_class": "7"}) == thunes_payout.SUCCESS
    assert thunes_payout.classify_status({"status_message": "DECLINED-INVALID-BENEFICIARY-DETAILS"}) \
        == thunes_payout.FAILURE
    assert thunes_payout.classify_status({"status_class": "5", "status_class_message": "SUBMITTED"}) \
        == thunes_payout.IN_FLIGHT


# --------------------------------------------------------------------------
# Daraja
# --------------------------------------------------------------------------
def _pending_daraja(env, monkeypatch):
    from app import mpesa_collection
    monkeypatch.setattr(mpesa_collection, "trigger_collection",
                        lambda tx_id, *a, **k: {"status": "pending", "method": "daraja",
                                                "reference": "ws_CO_123", "simulated": False})
    env.dial(SENDER, SAFARICOM, KE_TO_TZ)
    return env.last_tx()


def _stk(amount, code=0):
    return {"Body": {"stkCallback": {"CheckoutRequestID": "ws_CO_123", "ResultCode": code,
            "CallbackMetadata": {"Item": [{"Name": "Amount", "Value": amount},
                                          {"Name": "MpesaReceiptNumber", "Value": "QAB123"}]}}}}


def test_daraja_underpayment_does_not_complete(env, monkeypatch):
    _pending_daraja(env, monkeypatch)
    env.client.post("/ussd/webhook/mpesa-callback", json=_stk(1))
    assert env.last_tx()["collection_status"] == "pending"


def test_daraja_full_payment_completes_once(env, monkeypatch):
    import math
    tx = _pending_daraja(env, monkeypatch)
    before = env.float("TANZANIA")
    for _ in range(2):
        env.client.post("/ussd/webhook/mpesa-callback", json=_stk(math.ceil(tx["send_amount"])))
    done = env.last_tx()
    assert done["status"] == ledger.STATUS_COMPLETE and done["mpesa_receipt"] == "QAB123"
    assert env.float("TANZANIA") == before - 100000


# --------------------------------------------------------------------------
# Merchant Payment now actually pays the merchant
# --------------------------------------------------------------------------
def test_kenyan_merchant_payment_is_settled_via_b2c(env):
    env.dial(SENDER, SAFARICOM, KE_MERCHANT)
    tx = env.last_tx()
    assert tx["status"] == ledger.STATUS_COMPLETE
    assert tx["payout_status"] == "confirmed" and tx["payout_method"] == "simulated"


def test_non_kenyan_merchant_payment_awaits_manual_settlement(env):
    env.dial("+256700000001", MTN_UGANDA, ["1", "4", "256700000009", "Duka", "5000", "1"])
    tx = env.last_tx()
    assert tx["status"] == ledger.STATUS_AWAITING_MERCHANT_SETTLEMENT


def test_otp_codes_are_numeric_and_correct_length(env):
    from app import otp
    tx_id = ledger.new_transaction("s", "merchant_payment", SENDER, 10, "KES")
    code = otp.generate_and_send(tx_id, SENDER)
    assert code.isdigit() and len(code) == otp.OTP_LENGTH
    assert not otp.verify(tx_id, "x" * otp.OTP_LENGTH)
    assert otp.verify(tx_id, code)
