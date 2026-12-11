"""Overview of the live database connection. Counts come from PostgreSQL."""

from __future__ import annotations

import streamlit as st

from backend.services.auth_service import AuthenticatedUser
from backend.services.dataset_service import count_accessible_datasets
from backend.services.health_service import database_status
from frontend.ui.db import DatabaseUnavailable, call_db


def render_overview(user: AuthenticatedUser) -> None:
    st.title("Overview")
    st.caption("These figures are read from the application database on each visit.")
    try:
        status = call_db(database_status)
        dataset_count = call_db(count_accessible_datasets, user)
    except DatabaseUnavailable as exc:
        st.error(str(exc))
        return

    connected, vector, schema, datasets_col = st.columns(4)
    connected.metric("Database", "Connected" if status.connected else "Unavailable")
    vector.metric("pgvector", status.pgvector_version or "Not installed")
    schema.metric("Application tables", f"{len(status.tables)} present")
    datasets_col.metric("Accessible datasets", dataset_count)

    st.subheader("Connection")
    st.write(
        {
            "PostgreSQL": status.server_version,
            "Database name": status.database_name,
            "Registered users": status.user_count,
            "Signed in": user.email,
        }
    )
    if status.missing_tables:
        st.error("The schema is missing tables: " + ", ".join(status.missing_tables))
    elif status.pgvector_version is None:
        st.warning("PostgreSQL is connected, but the pgvector extension is not installed.")
    else:
        st.success(
            "PostgreSQL and pgvector are ready for data quality, analytics, pipelines, AI, and reporting."
        )

    st.subheader("Core Workflows")
    st.caption(
        "Register datasets under **Datasets**, inspect schema & quality, run cleaning, analytics, "
        "and anomaly detection, schedule automated pipelines, query findings with the AI Assistant, "
        "and export PDF/CSV reports."
    )

    with st.expander("System health & database tables"):
        st.dataframe(
            {"table": list(status.tables)},
            hide_index=True,
            width="stretch",
        )
