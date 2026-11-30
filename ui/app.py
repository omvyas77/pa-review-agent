"""The review console (Streamlit): ``make ui`` locally, ECS Express Mode when deployed.

A password gate first: the password is the API's shared secret, checked by calling the API.
Then five screens: Submit, Queue, Case, Metrics and Policy Q&A. Every screen talks only to the
PA API (``PA_API_URL``), so the console needs no AWS permissions at all.
"""

from __future__ import annotations

import os

import streamlit as st
from api_client import Api, ApiError

API_URL = os.environ.get("PA_API_URL", "http://127.0.0.1:8000")

st.set_page_config(page_title="PA review console", page_icon=":material/fact_check:", layout="wide")


def login() -> None:
    st.title("Prior-authorization review console")
    st.caption("Synthetic data only. No real patient information is shown here.")
    with st.form("login"):
        password = st.text_input("Console password", type="password")
        if st.form_submit_button("Sign in") and password:
            try:
                Api(API_URL, password).metrics()
            except ApiError as error:
                st.error("Wrong password." if error.status == 401 else str(error))
                return
            st.session_state["secret"] = password
            st.rerun()


if "secret" not in st.session_state:
    login()
    st.stop()

with st.sidebar:
    st.text_input(
        "Reviewer id (for clinician actions)",
        key="reviewer_id",
        placeholder="e.g. dr-lee",
        help="Recorded in the audit trail as clinician:<id>.",
    )
    st.caption("Synthetic data only")
    if st.button("Sign out"):
        st.session_state.clear()
        st.rerun()

pages = [
    st.Page("screens/submit.py", title="Submit", icon=":material/upload_file:", default=True),
    st.Page("screens/queue.py", title="Queue", icon=":material/inbox:"),
    st.Page("screens/case.py", title="Case", icon=":material/fact_check:"),
    st.Page("screens/metrics.py", title="Metrics", icon=":material/monitoring:"),
    st.Page("screens/policy.py", title="Policy Q&A", icon=":material/menu_book:"),
]
st.navigation(pages).run()
