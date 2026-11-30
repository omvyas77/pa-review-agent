"""Shared bits for the screens: the API client for this session, case navigation and tables."""

from __future__ import annotations

import os
from typing import Any

import pandas as pd
import streamlit as st
from api_client import Api
from views import VALUE_COLORS

API_URL = os.environ.get("PA_API_URL", "http://127.0.0.1:8000")


def api() -> Api:
    return Api(API_URL, st.session_state["secret"])


def open_case(case_id: str) -> None:
    st.session_state["case_id"] = case_id
    st.switch_page("screens/case.py")


def _value_color(value: object) -> str:
    color = VALUE_COLORS.get(str(value))
    return f"color: {color}; font-weight: 500" if color else ""


def table(
    rows: list[dict[str, Any]], labels: dict[str, str], colored: tuple[str, ...] = ()
) -> None:
    """A full-width table with sentence-case headers (``labels``: row key -> header).

    Values in the ``colored`` columns that carry a meaning, like met / not met or a case
    status, get that meaning's color from ``views.VALUE_COLORS``; everything else stays ink.
    """
    if not rows:
        st.dataframe(rows, hide_index=True, width="stretch")
        return
    frame = pd.DataFrame(rows)
    columns = [c for c in colored if c in frame.columns]
    data: Any = frame.style.map(_value_color, subset=columns) if columns else frame
    st.dataframe(
        data,
        hide_index=True,
        width="stretch",
        column_config={key: label for key, label in labels.items() if key in frame.columns},
    )
