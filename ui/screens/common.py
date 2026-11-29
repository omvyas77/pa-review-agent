"""Shared bits for the screens: the API client for this session and case navigation."""

from __future__ import annotations

import os

import streamlit as st
from api_client import Api

API_URL = os.environ.get("PA_API_URL", "http://127.0.0.1:8000")


def api() -> Api:
    return Api(API_URL, st.session_state["secret"])


def open_case(case_id: str) -> None:
    st.session_state["case_id"] = case_id
    st.switch_page("screens/case.py")
