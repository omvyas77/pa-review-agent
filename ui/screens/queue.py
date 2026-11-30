"""The review queue: cases the agent routed to a clinician or pended for documents."""

from __future__ import annotations

import streamlit as st
from api_client import ApiError

from screens.common import api, open_case, table

STATUSES = [
    "ROUTED",
    "PENDED",
    "ERROR",
    "APPROVED",
    "CLINICIAN_APPROVED",
    "CLINICIAN_DENIED",
    "RECEIVED",
    "RUNNING",
]

st.title("Review queue")
chosen = st.multiselect("Statuses", STATUSES, default=["ROUTED", "PENDED", "ERROR"])
if not chosen:
    st.stop()
try:
    rows = api().cases(chosen, limit=100)
except ApiError as error:
    st.error(str(error))
    st.stop()

if not rows:
    st.info("No cases with these statuses.")
    st.stop()

queue = [
    {
        "case": row["case_id"],
        "status": row["status"],
        "HCPCS": row["hcpcs"],
        "policy": row.get("policy_id") or "",
        "reason codes": ", ".join(row.get("reason_codes", [])),
        "demo case": row.get("source_case_id") or "",
        "submitted": row["created_at"][:19].replace("T", " "),
    }
    for row in rows
]
table(
    queue,
    {
        "case": "Case",
        "status": "Status",
        "HCPCS": "HCPCS",
        "policy": "Policy",
        "reason codes": "Reason codes",
        "demo case": "Demo case",
        "submitted": "Submitted",
    },
    colored=("status",),
)
selected = st.selectbox("Open a case", [row["case_id"] for row in rows])
if st.button("Open", type="primary") and selected:
    open_case(selected)
