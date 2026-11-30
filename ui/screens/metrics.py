"""Headline numbers from the latest committed eval runs (agent replays)."""

from __future__ import annotations

import streamlit as st
from api_client import ApiError
from views import rate

from screens.common import api, table

st.title("Eval metrics")
st.write(
    "From the latest committed eval runs. False approvals must stay at zero: the agent may "
    "only approve when every criterion is met by verified evidence."
)
try:
    runs = api().metrics()["runs"]
except ApiError as error:
    st.error(str(error))
    st.stop()

for run in runs:
    st.subheader(run["description"])
    tiles = st.columns(4)
    tiles[0].metric(
        "False approvals", f"{run['false_approvals']['k']}/{run['false_approvals']['n']}"
    )
    tiles[1].metric("Decision accuracy", f"{run['decision_accuracy']['value']:.1%}")
    tiles[2].metric("Citation validity", f"{run['citation_validity']['value']:.1%}")
    # Four decimals, the same money format as the case and Policy Q&A screens.
    tiles[3].metric("Cost per case", f"${run['cost_mean_usd']:.4f}")
    st.write(
        f"False approvals {rate(run['false_approvals'])}; accuracy "
        f"{rate(run['decision_accuracy'])}; criteria {rate(run['criterion_accuracy'])}; "
        f"facts {rate(run['fact_accuracy'])}. Latency p50 {run['latency_p50_s']:.1f} s, "
        f"p95 {run['latency_p95_s']:.1f} s (replay)."
    )
    table(
        [
            {
                "gate": g["name"],
                "threshold": g["threshold"],
                "value": g["value"],
                "result": "pass" if g["passed"] else "fail",
            }
            for g in run["gates"]
        ],
        {"gate": "Gate", "threshold": "Threshold", "value": "Value", "result": "Result"},
        colored=("result",),
    )
    st.caption(f"Run {run['run_id']}, git {run['git_sha']}, model {run['model_id']}")
