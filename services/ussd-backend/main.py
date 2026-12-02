import hashlib
import hmac
import json
import logging
import math

from flask import Flask, jsonify, request

from app import config, ledger, ussd_router

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("vuka.main")

app = Flask(__name__)

with app.app_context():
    ledger.init_db()
    logger.info("Vuka USSD backend starting. Simulation status: %s", config.simulation_summary())


# =============================================================================
# Webhook trust model (see ARCHITECTURE.md -> "Webhook security")
#
# No callback is ever trusted on its say-so. Each route either:
#   (a) re-reads the authoritative status from the provider with our own
#       credentials (Thunes payout + Thunes Accept -- their callbacks are
#       unsigned, and Accept's is only a ping), or
#   (b) verifies an HMAC signature with a shared secret (bank partners,
#       Onafriq, MTN MoMo direct) -- and rejects outright when unconfigured, or
#   (c) matches a provider-issued reference that only we and the provider
#       know, against a row we parked in a pending state (Daraja STK / B2C).
# On top of that, every state change is an atomic compare-and-set
# (ledger.transition_transaction), so a replayed or duplicated callback can
# never confirm a collection or dispatch a payout twice.
# =============================================================================


def _hmac_ok(secret: str, raw_body: bytes, provided: str) -> bool:
    if not (secret and provided):
        return False
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, provided.strip().lower())


@app.route("/ussd/", methods=["POST"])
def ussd_webhook():
    session_id = request.form.get("sessionId", "")
    phone_number = request.form.get("phoneNumber", "")
    text = request.form.get("text", "")
    network_code = request.form.get("networkCode")

    response = ussd_router.handle_request(session_id, phone_number, text, network_code)
    return response, 200, {"Content-Type": "text/plain"}


# -----------------------------------------------------------------------------
# Payout resolution (shared by every payout rail)
# -----------------------------------------------------------------------------
def _resolve_payout(tx: dict, succeeded: bool, reference: str = None):
    """Applies a VERIFIED payout outcome exactly once. Float is only released
    by the caller that wins the transition, so a repeated failure callback
    can't inflate the float pool either."""
    tx_id = tx["id"]
    if succeeded:
        fields = {"payout_status": "confirmed"}
        if reference:
            fields["payout_reference"] = reference
        if ledger.transition_transaction(tx_id, "payout_status", ("pending", "dispatched", None), **fields):
            ledger.update_transaction(tx_id, status=ledger.STATUS_COMPLETE)
    else:
        if ledger.transition_transaction(tx_id, "payout_status", ("pending", "dispatched", None),
                                         payout_status="failed"):
            if tx.get("corridor") and tx.get("payout_amount"):
                ledger.adjust_float_pool(tx["corridor"], tx["payout_amount"])
            ledger.update_transaction(tx_id, status=ledger.STATUS_FAILED)


def _awaiting_payout(tx: dict) -> bool:
    return tx.get("status") == ledger.STATUS_DISPATCHING_PAYOUT


@app.route("/ussd/webhook/thunes-callback", methods=["POST"])
def thunes_callback():
    """Thunes Money Transfer callback. Unsigned per Thunes' docs, so the posted
    status is ignored: we look the transaction up ourselves and act only on
    what Thunes' API says."""
    from app import thunes_payout

    payload = request.get_json(silent=True) or {}
    tx_id = payload.get("external_id")
    tx = ledger.get_transaction(tx_id) if tx_id else None
    # Always 2XX for unknown/irrelevant callbacks so Thunes doesn't retry forever.
    if not tx or tx.get("payout_method") != "thunes" or not _awaiting_payout(tx):
        logger.info("thunes_callback: nothing to do for external_id=%s", tx_id)
        return jsonify({"ok": True}), 200

    status = thunes_payout.get_transaction_status(thunes_id=tx.get("payout_reference"), external_id=tx_id)
    if not status.get("ok") or status.get("external_id") not in (None, tx_id):
        logger.warning("thunes_callback: could not verify status for tx %s -- leaving pending", tx_id)
        return jsonify({"ok": True}), 200

    if status["outcome"] == thunes_payout.SUCCESS:
        _resolve_payout(tx, True, status.get("id"))
    elif status["outcome"] == thunes_payout.FAILURE:
        logger.warning("thunes_callback: tx %s payout failed (%s)", tx_id, status.get("status_message"))
        _resolve_payout(tx, False)
    return jsonify({"ok": True}), 200


@app.route("/ussd/webhook/bank-callback", methods=["POST"])
def bank_callback():
    """Per-corridor bank-partner payout result (Tier 2 fallback). Must carry
    X-Vuka-Signature = HMAC-SHA256 over the canonical JSON body (sorted keys,
    compact separators -- the same scheme Vuka signs outbound requests with),
    keyed by that corridor's BANK_PARTNER_<CORRIDOR>_SIGNING_SECRET."""
    from app import bank_adapters

    corridor = request.headers.get("X-Vuka-Bank-Partner", "")
    partner = config.BANK_PARTNERS.get(corridor)
    payload = request.get_json(silent=True)
    if not partner or not partner.get("signing_secret") or not isinstance(payload, dict):
        return jsonify({"error": "unauthorized"}), 401
    expected = bank_adapters._sign(partner["signing_secret"], payload)
    if not hmac.compare_digest(expected, request.headers.get("X-Vuka-Signature", "")):
        logger.warning("bank_callback: bad signature for corridor %s", corridor)
        return jsonify({"error": "unauthorized"}), 401

    tx_id = payload.get("transaction_id") or payload.get("external_id")
    tx = ledger.get_transaction(tx_id) if tx_id else None
    if not tx or tx.get("corridor") != corridor or tx.get("payout_method") != "bank_partner":
        return jsonify({"error": "unknown transaction"}), 404
    if not _awaiting_payout(tx):
        return jsonify({"ok": True, "note": "already resolved"}), 200

    status = payload.get("status")
    if status in ("success", "confirmed", "SUCCESSFUL"):
        _resolve_payout(tx, True, payload.get("reference"))
    elif status in ("failed", "FAILED"):
        _resolve_payout(tx, False)
    else:
        logger.warning("bank_callback: unrecognized status '%s' for tx %s", status, tx_id)
    return jsonify({"ok": True}), 200


# -----------------------------------------------------------------------------
# Collection resolution (shared by every collection rail)
# -----------------------------------------------------------------------------
def _resolve_collection(tx: dict, succeeded: bool, receipt: str = None):
    """Applies a VERIFIED collection outcome exactly once: only the caller that
    moves collection_status out of 'pending' gets to call complete_transfer()."""
    tx_id = tx["id"]
    if succeeded:
        fields = {"collection_status": "confirmed"}
        if receipt:
            fields["mpesa_receipt"] = receipt
        if ledger.transition_transaction(tx_id, "collection_status", ("pending",), **fields):
            ussd_router.complete_transfer(tx_id)
        else:
            logger.info("collection for %s already resolved -- ignoring duplicate", tx_id)
    else:
        if ledger.transition_transaction(tx_id, "collection_status", ("pending",), collection_status="failed"):
            ledger.update_transaction(tx_id, status=ledger.STATUS_FAILED)


@app.route("/ussd/webhook/mpesa-callback", methods=["POST"])
def mpesa_callback():
    """Safaricom Daraja STK Push result. Safaricom's callback carries no
    signature, so authenticity comes from the CheckoutRequestID (issued by
    Safaricom to us only) matching a transaction this app parked in pending
    collection state -- plus the paid amount matching what we asked for."""
    payload = request.get_json(silent=True) or {}
    accepted = (jsonify({"ResultCode": 0, "ResultDesc": "Accepted"}), 200)
    try:
        stk_callback = payload["Body"]["stkCallback"]
    except (KeyError, TypeError):
        logger.warning("mpesa_callback: payload missing Body.stkCallback")
        return accepted

    checkout_request_id = stk_callback.get("CheckoutRequestID")
    if not checkout_request_id:
        return accepted

    tx = ledger.get_transaction_by_pending_collection_reference(checkout_request_id)
    if not tx or tx.get("collection_method") != "daraja":
        logger.warning("mpesa_callback: %s does not match a pending Daraja collection -- ignoring",
                       checkout_request_id)
        return accepted

    if stk_callback.get("ResultCode") == 0:
        items = {i.get("Name"): i.get("Value") for i in stk_callback.get("CallbackMetadata", {}).get("Item", [])}
        paid = items.get("Amount")
        try:
            amount_ok = paid is not None and float(paid) >= math.ceil(tx["send_amount"])
        except (TypeError, ValueError):
            amount_ok = False
        if not amount_ok:
            logger.error("mpesa_callback: tx %s paid amount %s != expected %s -- not completing",
                         tx["id"], paid, tx["send_amount"])
            return accepted
        _resolve_collection(tx, True, receipt=items.get("MpesaReceiptNumber"))
    else:
        _resolve_collection(tx, False)
    return accepted


@app.route("/ussd/webhook/mpesa-b2c-result", methods=["POST"])
def mpesa_b2c_result():
    """Daraja B2C result (merchant settlement + rate-expiry refunds). Unsigned,
    so -- like STK -- it only acts on a ConversationID that matches a payout
    this app itself parked as pending."""
    payload = request.get_json(silent=True) or {}
    accepted = (jsonify({"ResultCode": 0, "ResultDesc": "Accepted"}), 200)
    result = payload.get("Result") or {}
    conversation_id = result.get("ConversationID")
    if not conversation_id:
        return accepted

    with ledger.get_conn() as conn:
        row = conn.execute(
            "SELECT id FROM transactions WHERE payout_reference = ? AND payout_status = 'pending' "
            "AND payout_method = 'daraja_b2c'",
            (conversation_id,),
        ).fetchone()
    if not row:
        logger.info("mpesa_b2c_result: no pending B2C payout for %s (refund result or replay)", conversation_id)
        return accepted

    tx = ledger.get_transaction(row["id"])
    _resolve_payout(tx, result.get("ResultCode") == 0)
    return accepted


@app.route("/ussd/webhook/thunes-collection-callback", methods=["POST"])
def thunes_collection_callback():
    """Thunes Accept notification. Per Thunes' docs this is only a PING that
    something changed -- it carries no status. We re-read each candidate
    payment order from Thunes and act on that. If the ping names no order, we
    reconcile every pending Thunes Accept collection."""
    from app import thunes_collection

    payload = request.get_json(silent=True) or {}
    hint = payload.get("external_id") or payload.get("id")

    with ledger.get_conn() as conn:
        if hint:
            rows = conn.execute(
                "SELECT id FROM transactions WHERE collection_status = 'pending' "
                "AND collection_method = 'thunes_accept' AND (id = ? OR collection_reference = ?)",
                (hint, hint),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id FROM transactions WHERE collection_status = 'pending' "
                "AND collection_method = 'thunes_accept' ORDER BY created_at DESC LIMIT 50"
            ).fetchall()

    for row in rows:
        tx = ledger.get_transaction(row["id"])
        order = thunes_collection.get_payment_order(tx.get("collection_reference") or tx["id"])
        if not order.get("ok") or order.get("external_id") not in (None, tx["id"]):
            continue
        if order["outcome"] == thunes_collection.SUCCESS:
            try:
                amount_ok = order.get("amount") is None or float(order["amount"]) >= float(tx["send_amount"])
            except (TypeError, ValueError):
                amount_ok = False
            if not amount_ok:
                logger.error("thunes_collection_callback: tx %s order amount %s < expected %s",
                             tx["id"], order.get("amount"), tx["send_amount"])
                continue
            _resolve_collection(tx, True)
        elif order["outcome"] == thunes_collection.FAILURE:
            _resolve_collection(tx, False)
    return jsonify({"ok": True}), 200


def _signed_collection_callback(source: str, method: str, secret: str):
    """Onafriq / MTN MoMo direct: these callbacks DO echo our external_id, which
    is exactly why they must be signed -- the tx id alone is not a secret.
    Rejected (401) when the shared secret isn't configured."""
    raw = request.get_data()
    if not secret:
        logger.error("%s callback rejected: no webhook secret configured", source)
        return jsonify({"error": "webhook secret not configured"}), 401
    if not _hmac_ok(secret, raw, request.headers.get("X-Vuka-Webhook-Signature", "")):
        logger.warning("%s callback rejected: bad signature", source)
        return jsonify({"error": "unauthorized"}), 401

    try:
        payload = json.loads(raw or b"{}")
    except ValueError:
        return jsonify({"error": "bad json"}), 400
    tx_id = payload.get("transaction_id") or payload.get("external_id")
    tx = ledger.get_transaction(tx_id) if tx_id else None
    if not tx or tx.get("collection_method") != method:
        logger.warning("%s callback for unknown/mismatched transaction %s", source, tx_id)
        return jsonify({"ok": True}), 200

    status = payload.get("status")
    if status in ("success", "confirmed", "SUCCESSFUL", "COMPLETED"):
        _resolve_collection(tx, True, receipt=payload.get("receipt"))
    elif status in ("failed", "FAILED", "CANCELLED"):
        _resolve_collection(tx, False)
    else:
        logger.warning("%s callback: unrecognized status '%s' for tx %s", source, status, tx_id)
    return jsonify({"ok": True}), 200


@app.route("/ussd/webhook/onafriq-callback", methods=["POST"])
def onafriq_callback():
    return _signed_collection_callback("onafriq", "onafriq", config.ONAFRIQ_WEBHOOK_SECRET)


@app.route("/ussd/webhook/momo-callback", methods=["POST"])
def momo_callback():
    return _signed_collection_callback("momo_direct", "momo_direct", config.MOMO_WEBHOOK_SECRET)


@app.route("/ussd/healthz", methods=["GET"])
def healthz():
    return jsonify({"status": "ok", "simulation": config.simulation_summary()}), 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000)
