"""Shared page chrome for the forest and ivory theme."""

from __future__ import annotations

import streamlit as st


def apply_theme() -> None:
    st.markdown(
        """
        <style>
        .stApp { background: #F7F4EC; }
        [data-testid="stSidebar"] {
            background: #E7EFE4;
            border-right: 1px solid #D5DDD0;
        }
        [data-testid="stMetric"] {
            background: #FFFDF8;
            border: 1px solid #D7E0D4;
            padding: 12px 14px;
            border-radius: 8px;
        }
        h1, h2, h3 { letter-spacing: -0.02em; }
        </style>
        """,
        unsafe_allow_html=True,
    )
