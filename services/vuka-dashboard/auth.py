"""
Login gate for the treasury dashboard.

The dashboard can change live margins and clear/escalate AML flags, so it
must never be reachable without a login. Users come from VUKA_DASHBOARD_USERS:

    VUKA_DASHBOARD_USERS="mlro@vuka.africa:<sha256-hex>,ops@vuka.africa:<sha256-hex>"

Each password is stored as a SHA-256 hex digest (never plaintext in env).
Generate one with:

    python3 -c "import hashlib,getpass;print(hashlib.sha256(getpass.getpass().encode()).hexdigest())"

Fail closed: if VUKA_DASHBOARD_USERS is unset or empty the dashboard refuses
to render at all. The logged-in identity is what gets written as
compliance_flags.resolved_by -- not a free-text box anyone can fill in.
"""
import hashlib
import hmac
import os
import time

import streamlit as st

_MAX_FAILURES = 5
_LOCKOUT_SECONDS = 300


def _load_users() -> dict:
    users = {}
    for entry in os.environ.get("VUKA_DASHBOARD_USERS", "").split(","):
        if ":" not in entry:
            continue
        name, digest = entry.rsplit(":", 1)
        name, digest = name.strip(), digest.strip().lower()
        if name and len(digest) == 64:
            users[name] = digest
    return users


def require_login() -> str:
    """Renders the login form and stops the script until a user is signed in.
    Returns the signed-in user's identity."""
    if st.session_state.get("vuka_user"):
        with st.sidebar:
            st.caption(f"Signed in as **{st.session_state['vuka_user']}**")
            if st.button("Sign out"):
                st.session_state.pop("vuka_user", None)
                st.rerun()
        return st.session_state["vuka_user"]

    users = _load_users()
    if not users:
        st.error(
            "Dashboard locked: no users configured. Set VUKA_DASHBOARD_USERS "
            "(see services/vuka-dashboard/auth.py for the format) and restart."
        )
        st.stop()

    locked_until = st.session_state.get("vuka_locked_until", 0)
    if time.time() < locked_until:
        st.error("Too many failed attempts. Try again in a few minutes.")
        st.stop()

    st.subheader("Sign in")
    with st.form("vuka_login"):
        name = st.text_input("Email")
        password = st.text_input("Password", type="password")
        submitted = st.form_submit_button("Sign in")

    if submitted:
        expected = users.get(name.strip())
        supplied = hashlib.sha256(password.encode("utf-8")).hexdigest()
        # compare against a dummy digest for unknown users so timing doesn't leak which emails exist
        if hmac.compare_digest(expected or "0" * 64, supplied) and expected:
            st.session_state["vuka_user"] = name.strip()
            st.session_state["vuka_failures"] = 0
            st.rerun()
        failures = st.session_state.get("vuka_failures", 0) + 1
        st.session_state["vuka_failures"] = failures
        if failures >= _MAX_FAILURES:
            st.session_state["vuka_locked_until"] = time.time() + _LOCKOUT_SECONDS
            st.session_state["vuka_failures"] = 0
        st.error("Incorrect email or password.")
    st.stop()
