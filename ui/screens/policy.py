"""Ask about NCD 240.4 (CPAP) or NCD 240.2 (home oxygen); answers cite the policy passages."""

from __future__ import annotations

import streamlit as st
from api_client import ApiError

from screens.common import api

st.title("Policy Q&A")
st.write("Answers come only from the coverage policy text and cite the passages they use.")
with st.form("ask"):
    question = st.text_input(
        "Question", placeholder="What AHI qualifies for CPAP without symptoms?"
    )
    asked = st.form_submit_button("Ask", type="primary")
if asked and question:
    try:
        answer = api().ask(question)
    except ApiError as error:
        st.error(str(error))
        st.stop()
    st.write(answer["answer"])
    if not answer["grounded"]:
        st.warning("The grounding check intervened on this answer.")
    for passage in answer["citations"] or answer["passages"]:
        with st.expander(passage["source_id"]):
            st.write(passage["text"])
    st.caption(
        f"Prompt {answer['prompt_version']}, model {answer['model_id']}, ${answer['cost_usd']:.4f}"
    )
