import itertools
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import main  # noqa: E402
from app import config, ledger, otp  # noqa: E402

_session_ids = itertools.count()


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Fresh ledger per test, all integrations simulated, OTP codes captured."""
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "vuka.db"))
    ledger.init_db()
    codes = {}
    monkeypatch.setattr(otp, "_send_sms", lambda phone, code: codes.__setitem__(phone, code))
    client = main.app.test_client()

    def dial(phone, network_code, inputs):
        """Drives a USSD session through `inputs`, answering the OTP prompt
        automatically. Returns the final response text."""
        sid = f"s{next(_session_ids)}"
        text, resp = "", None
        steps = [""] + list(inputs)
        for step in steps:
            text = step if not text else f"{text}*{step}"
            if step == "":
                text = ""
            resp = client.post("/ussd/", data={
                "sessionId": sid, "phoneNumber": phone, "text": text, "networkCode": network_code,
            }).data.decode()
            if "OTP" in resp and phone in codes:
                code = codes.pop(phone)
                text = f"{text}*{code}"
                resp = client.post("/ussd/", data={
                    "sessionId": sid, "phoneNumber": phone, "text": text, "networkCode": network_code,
                }).data.decode()
        return resp

    class Env:
        pass

    e = Env()
    e.client, e.dial, e.codes = client, dial, codes
    e.float = lambda corridor: ledger.get_float_pool(corridor)["balance"]

    def only_tx():
        with ledger.get_conn() as conn:
            row = conn.execute("SELECT id FROM transactions ORDER BY created_at DESC LIMIT 1").fetchone()
        return ledger.get_transaction(row["id"])

    e.last_tx = only_tx
    return e


# Kenya sender (Safaricom) -> Tanzania, 100,000 TZS
KE_TO_TZ = ["1", "1", "2", "255700000002", "Jane Doe", "100000", "1"]
# Kenya sender, merchant payment of 500 KES
KE_MERCHANT = ["1", "4", "254700000009", "Mama Mboga", "500", "1"]
