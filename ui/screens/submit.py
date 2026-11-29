"""Submit a prior-authorization request: a demo case or an uploaded PAS-style Bundle."""

from __future__ import annotations

import json

import streamlit as st
from api_client import ApiError
from views import demo_cases

from screens.common import api, open_case

st.title("Submit a request")
st.write(
    "The API answers at once with a queued ClaimResponse; the agent then runs in the "
    "background (10 to 30 seconds). Open the case to watch it finish."
)

demo, upload = st.tabs(["Demo case", "Upload a Bundle"])

with demo:
    cases = demo_cases()
    choice = st.selectbox(
        "Case",
        cases,
        format_func=lambda c: f"{c.case_id}: {c.title}",
    )
    if choice is not None:
        codes = ", ".join(choice.expected_reason_codes) or "none"
        st.caption(f"Hand-written label: {choice.expected_outcome} (reason codes: {codes})")
        if st.button("Submit demo case", type="primary"):
            try:
                case_id = api().submit(choice.bundle)
            except ApiError as error:
                st.error(str(error))
            else:
                st.session_state.setdefault("submitted", []).insert(0, (case_id, choice.case_id))
                open_case(case_id)

with upload:
    file = st.file_uploader("PAS-style request Bundle (JSON)", type=["json"])
    if file is not None and st.button("Submit Bundle"):
        try:
            case_id = api().submit(json.loads(file.getvalue()))
        except (ApiError, ValueError) as error:
            st.error(str(error))
        else:
            st.session_state.setdefault("submitted", []).insert(0, (case_id, file.name))
            open_case(case_id)

if st.session_state.get("submitted"):
    st.subheader("Submitted in this session")
    for case_id, source in st.session_state["submitted"][:10]:
        if st.button(f"{source} -> case {case_id}", key=f"open-{case_id}"):
            open_case(case_id)
