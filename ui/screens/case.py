"""One case: the agent's decision and evidence, the audit trail, and the human actions.

* While the agent runs (RECEIVED, RUNNING) the page refreshes itself every few seconds.
* A clinician can approve, deny (a reason is required) or ask for more information, but only
  on a case the agent routed, pended or failed. Agent approvals are final.
* A pended case takes new documents from the provider, which starts a new version.
"""

from __future__ import annotations

import time

import streamlit as st
from api_client import ApiError
from views import (
    AGENT_RUNNING,
    REVIEWABLE,
    STATUS_STYLE,
    audit_rows,
    case_facts,
    criteria_rows,
    document_reference,
    fact_rows,
    highlight,
    quotes_by_document,
    resubmission_for,
    status_line,
)

from screens.common import api, table

REFRESH_S = 3

st.title("Case")
case_id = st.text_input("Case id", value=st.session_state.get("case_id", ""))
if not case_id:
    st.info("Pick a case from the queue, or submit one.")
    st.stop()
st.session_state["case_id"] = case_id

try:
    case = api().case(case_id)
except ApiError as error:
    st.error(str(error))
    st.stop()

status = case["status"]
color = STATUS_STYLE.get(status, ("gray", status))[0]
st.subheader(f"{status} · version {case['version']}", divider=color)
st.markdown(status_line(status, case.get("reason_codes", [])))
st.caption(case_facts(case))
if case.get("review"):
    review = case["review"]
    st.info(f"Clinician {review['reviewer_id']}: {review['decision']}. {review['reason']}")
if case.get("errors"):
    st.warning("; ".join(f"{e['step']}: {e['kind']}" for e in case["errors"]))

if status in AGENT_RUNNING:
    st.info("The agent is working on this case; the page refreshes by itself.")
    time.sleep(REFRESH_S)
    st.rerun()

tabs = st.tabs(["Decision", "Evidence", "Letter", "Audit trail", "Actions"])

with tabs[0]:
    st.subheader("Criteria (computed by code from verified facts)")
    table(
        criteria_rows(case),
        {
            "criterion": "Criterion",
            "result": "Result",
            "requirement": "Requirement",
            "NCD text": "NCD text",
        },
        colored=("result",),
    )
    st.subheader("Reviewer summary")
    st.write(case.get("summary") or "None")
    policy = case.get("policy")
    if policy:
        st.caption(f"{policy['policy_id']}: {policy['title']}. Source: {policy['source_url']}")

with tabs[1]:
    st.subheader("Facts")
    table(
        fact_rows(case),
        {
            "fact": "Fact",
            "status": "Status",
            "value": "Value",
            "verified": "Verified",
            "documents": "Documents",
        },
        colored=("verified",),
    )
    documents = case.get("documents", [])
    if documents:
        quotes = quotes_by_document(case.get("fact_sheet"))
        chosen = st.selectbox(
            "Document",
            documents,
            format_func=lambda d: (
                f"{d['document_id']} ({d['source']}, "
                f"{len(quotes.get(d['document_id'], []))} quotes)"
            ),
        )
        if chosen is not None:
            # st.html keeps the <pre> line breaks (Markdown would collapse them); safe because
            # highlight() escapes the document text before adding <mark> tags.
            st.html(highlight(chosen["text"], quotes.get(chosen["document_id"], [])))

with tabs[2]:
    st.subheader("Letter to the provider")
    st.text(case.get("provider_letter") or "None")

with tabs[3]:
    table(
        audit_rows(case),
        {
            "time": "Time",
            "actor": "Actor",
            "event": "Event",
            "details": "Details",
            "sha256": "SHA-256",
        },
    )
    st.caption("Append-only: each event's details are fingerprinted (SHA-256).")

with tabs[4]:
    if status in REVIEWABLE:
        st.subheader("Clinician decision")
        reviewer = st.session_state.get("reviewer_id", "")
        with st.form("review"):
            decision = st.radio(
                "Decision", ["APPROVE", "DENY", "REQUEST_INFO"], horizontal=True, index=None
            )
            reason = st.text_area("Reason (required to deny or to request information)")
            if st.form_submit_button("Record decision", type="primary"):
                if not reviewer:
                    st.error("Enter your reviewer id in the sidebar first.")
                elif decision is None:
                    st.error("Choose a decision.")
                else:
                    try:
                        api().review(case_id, decision, reason, reviewer)
                    except ApiError as error:
                        st.error(str(error))
                    else:
                        st.success(f"Recorded {decision}.")
                        st.rerun()
    else:
        st.write("No clinician action: the case is " + status + ".")

    if status == "PENDED":
        st.subheader("Provider: send the missing documents")
        patient = case.get("patient_id", "")
        prepared = resubmission_for(case.get("source_case_id"))
        if prepared is not None:
            st.caption(f"A prepared demo document exists for {prepared.case_id}.")
            with st.expander(f"{prepared.type_display}, {prepared.date}"):
                st.text(prepared.text)
            if st.button("Send the prepared document", type="primary"):
                document = document_reference(
                    document_id=prepared.document_id,
                    patient_id=patient,
                    date=prepared.date,
                    text=prepared.text,
                    type_code=prepared.type_code,
                    type_display=prepared.type_display,
                    author=prepared.author,
                )
                try:
                    api().supporting_info(case_id, [document])
                except ApiError as error:
                    st.error(str(error))
                else:
                    st.rerun()
        with st.form("upload"):
            file = st.file_uploader("Or upload a plain-text document", type=["txt"])
            kind = st.text_input("Document type", value="Laboratory report")
            date = st.date_input("Document date")
            if st.form_submit_button("Send document") and file is not None:
                document = document_reference(
                    document_id=f"doc-upload-{int(time.time())}",
                    patient_id=patient,
                    date=date.isoformat(),
                    text=file.getvalue().decode("utf-8"),
                    type_code="11502-2",
                    type_display=kind,
                    author="Submitting provider",
                )
                try:
                    api().supporting_info(case_id, [document])
                except ApiError as error:
                    st.error(str(error))
                else:
                    st.rerun()
