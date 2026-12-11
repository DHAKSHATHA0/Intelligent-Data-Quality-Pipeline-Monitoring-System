"""Profile, sign-in session, and administrator account controls."""

from __future__ import annotations

import streamlit as st

from backend.core.constants import role_label
from backend.database.models import UserRole
from backend.services.auth_service import (
    AuthenticatedUser,
    list_users,
    session_expires_at,
    set_user_active,
)
from backend.services.authorization import user_can_manage_pipelines
from backend.services.errors import AuthError, PermissionDenied
from frontend.ui.db import DatabaseUnavailable, call_db


def render_account(user: AuthenticatedUser, token: str) -> None:
    st.title("Account")
    left, right = st.columns(2)
    left.write(
        {
            "Name": user.full_name,
            "Username": user.username,
            "Email": user.email,
            "Role": role_label(user.role),
            "Status": "Active" if user.is_active else "Disabled",
        }
    )
    try:
        expires = call_db(session_expires_at, token)
    except DatabaseUnavailable as exc:
        st.error(str(exc))
        return
    if expires is None:
        st.warning("This sign-in session is no longer valid.")
    else:
        right.write({"Session expires": expires.strftime("%Y-%m-%d %H:%M UTC")})

    pipeline_access = "Allowed" if user_can_manage_pipelines(user) else "Not allowed for this role"
    st.write({"Pipeline management": pipeline_access})
    st.caption("Pipeline execution permissions are enforced across the Pipelines view and backend services.")

    if user.role != UserRole.ADMIN:
        st.info("Account administration is limited to administrators. You can review your own profile here.")
        return

    st.subheader("People")
    try:
        people = call_db(list_users, user)
    except DatabaseUnavailable as exc:
        st.error(str(exc))
        return
    except PermissionDenied as exc:
        st.error(str(exc))
        return

    st.dataframe(
        [
            {
                "Name": person.full_name,
                "Username": person.username,
                "Email": person.email,
                "Role": role_label(person.role),
                "Status": "Active" if person.is_active else "Disabled",
            }
            for person in people
        ],
        hide_index=True,
        width="stretch",
    )

    labels = {f"{person.username} ({person.email})": person for person in people}
    selected = st.selectbox("Account", list(labels))
    target = labels[selected]
    action = "Disable account" if target.is_active else "Enable account"
    confirmed = st.checkbox(f"Confirm: {action.lower()} for {target.username}")
    if st.button(action, type="primary", disabled=not confirmed):
        try:
            call_db(set_user_active, user, target.id, active=not target.is_active)
        except DatabaseUnavailable as exc:
            st.error(str(exc))
            return
        except (AuthError, PermissionDenied) as exc:
            st.error(str(exc))
            return
        st.success(f"{target.username} is now {'disabled' if target.is_active else 'active'}.")
        st.rerun()
