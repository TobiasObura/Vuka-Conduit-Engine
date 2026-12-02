"""
MCC-MNC -> country/currency/carrier/corridor lookup.

Africa's Talking passes the sender's networkCode on every USSD request; this
maps that to a carrier name and, for KE, tells us to route collection via
Daraja instead of Onafriq. Only the core launch markets are filled in with
real MCC-MNC pairs; everything else safely falls back to "unknown carrier"
rather than guessing.
"""

# MCC-MNC -> profile. Values pulled from public GSMA network code listings.
NETWORK_PROFILES = {
    # Kenya
    "639-02": {"country": "Kenya", "currency": "KES", "carrier": "Safaricom", "corridor": "KENYA"},
    "639-03": {"country": "Kenya", "currency": "KES", "carrier": "Airtel Kenya", "corridor": "KENYA"},
    "639-07": {"country": "Kenya", "currency": "KES", "carrier": "Telkom Kenya", "corridor": "KENYA"},
    # Uganda
    "641-01": {"country": "Uganda", "currency": "UGX", "carrier": "MTN Uganda", "corridor": "UGANDA"},
    "641-10": {"country": "Uganda", "currency": "UGX", "carrier": "Airtel Uganda", "corridor": "UGANDA"},
    # Tanzania
    "640-04": {"country": "Tanzania", "currency": "TZS", "carrier": "Vodacom Tanzania", "corridor": "TANZANIA"},
    "640-02": {"country": "Tanzania", "currency": "TZS", "carrier": "Tigo Tanzania", "corridor": "TANZANIA"},
    "640-06": {"country": "Tanzania", "currency": "TZS", "carrier": "Airtel Tanzania", "corridor": "TANZANIA"},
    # Rwanda
    "635-10": {"country": "Rwanda", "currency": "RWF", "carrier": "MTN Rwanda", "corridor": "RWANDA"},
    "635-13": {"country": "Rwanda", "currency": "RWF", "carrier": "Airtel Rwanda", "corridor": "RWANDA"},
    # Ghana
    "620-01": {"country": "Ghana", "currency": "GHS", "carrier": "MTN Ghana", "corridor": "GHANA"},
    "620-02": {"country": "Ghana", "currency": "GHS", "carrier": "Vodafone Ghana", "corridor": "GHANA"},
    "620-06": {"country": "Ghana", "currency": "GHS", "carrier": "AirtelTigo Ghana", "corridor": "GHANA"},
}

SAFARICOM_CARRIER_NAME = "Safaricom"

# Africa's Talking's USSD sandbox reports networkCode 99999 -- treat it as
# Safaricom Kenya so the Daraja sandbox path can be exercised end to end.
_SANDBOX_CODES = {"99999": "639-02"}


def _normalize(network_code: str) -> str:
    """Africa's Talking sends networkCode as plain digits ("63902"); the table
    above is keyed "MCC-MNC" ("639-02"). Without this the lookup NEVER matched
    a real request: every sender fell back to Kenya/unknown carrier and
    Safaricom (and therefore Daraja) was never detected."""
    code = "".join(ch for ch in str(network_code or "") if ch.isdigit())
    if code in _SANDBOX_CODES:
        return _SANDBOX_CODES[code]
    if len(code) >= 5:
        return f"{code[:3]}-{code[3:]}"
    return code


def lookup(network_code: str) -> dict:
    """Returns a profile dict, or a safe 'unknown' fallback if the code isn't recognized."""
    profile = NETWORK_PROFILES.get(_normalize(network_code))
    if profile:
        return profile
    return {"country": None, "currency": None, "carrier": "unknown", "corridor": None}


def is_safaricom(network_code: str) -> bool:
    return lookup(network_code).get("carrier") == SAFARICOM_CARRIER_NAME
