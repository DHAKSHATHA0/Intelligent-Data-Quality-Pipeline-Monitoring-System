"""Streamlit entry point. Pages call services and do not own business rules."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import streamlit as st

from backend.core.config import get_settings
from backend.core.constants import role_label
from backend.core.logging import configure_logging
from backend.services.auth_service import logout, user_from_token
from frontend.ui.account_view import render_account
from frontend.ui.analytics_view import render_analytics
from frontend.ui.anomaly_view import render_anomalies
from frontend.ui.assistant_view import render_assistant
from frontend.ui.auth_view import render_auth
from frontend.ui.cleaning_view import render_cleaning
from frontend.ui.datasets_view import render_datasets
from frontend.ui.db import DatabaseUnavailable, call_db
from frontend.ui.overview_view import render_overview
from frontend.ui.pipelines_view import render_pipelines
from frontend.ui.profiling_view import render_profiling
from frontend.ui.quality_view import render_quality
from frontend.ui.reporting_view import render_reporting
from frontend.ui.theme import apply_theme


def main() -> None:
    st.set_page_config(page_title="Intelligent Data Quality", layout="wide")
    apply_theme()
    settings = get_settings()
    configure_logging(settings.log_level)
    settings.validate_for_runtime()

    token = st.session_state.get("session_token")
    user = None
    if token:
        try:
            user = call_db(user_from_token, token)
        except DatabaseUnavailable as exc:
            st.error(str(exc))
            st.stop()
        if user is None:
            st.session_state.pop("session_token", None)

    if user is None:
        render_auth()
        return

    st.sidebar.markdown("**Intelligent Data Quality**")
    st.sidebar.write(user.full_name)
    st.sidebar.caption(role_label(user.role))
    page = st.sidebar.radio(
        "Navigate",
        [
            "Overview",
            "Datasets",
            "Data Profiling",
            "Data Quality",
            "Data Cleaning",
            "Business Analytics",
            "Anomaly Detection",
            "Pipelines",
            "AI Assistant",
            "Reporting",
            "Account",
        ],
    )
    if st.sidebar.button("Sign out"):
        try:
            call_db(logout, token)
        except DatabaseUnavailable:
            pass
        st.session_state.pop("session_token", None)
        st.session_state.pop("ai_selected_conv_id", None)
        st.session_state.pop("reporting_selected_id", None)
        st.session_state.pop("anomaly_run_feedback_by_dataset", None)
        st.session_state.pop("anomaly_run_inflight", None)
        st.session_state.pop("selected_anomaly_run_id", None)
        st.session_state.pop("selected_dataset_id", None)
        st.rerun()

    if page == "Overview":
        render_overview(user)
    elif page == "Datasets":
        render_datasets(user)
    elif page == "Data Profiling":
        render_profiling(user)
    elif page == "Data Quality":
        render_quality(user)
    elif page == "Data Cleaning":
        render_cleaning(user)
    elif page == "Business Analytics":
        render_analytics(user)
    elif page == "Anomaly Detection":
        render_anomalies(user)
    elif page == "Pipelines":
        render_pipelines(user)
    elif page == "AI Assistant":
        render_assistant(user)
    elif page == "Reporting":
        render_reporting(user)
    else:
        render_account(user, token)


main()
