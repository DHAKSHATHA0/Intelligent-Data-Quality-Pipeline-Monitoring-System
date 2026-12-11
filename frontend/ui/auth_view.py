"""Sign-in and registration. Account rules live in the auth service."""

from __future__ import annotations

import streamlit as st
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

from backend.core.config import get_settings
from backend.core.constants import ROLE_LABELS
from backend.database.models import User, UserRole
from backend.database.session import session_scope
from backend.services.auth_service import create_user, login
from backend.services.errors import AuthError
from frontend.ui.db import DatabaseUnavailable, call_db

_PUBLIC_ROLES = (UserRole.DATA_ANALYST, UserRole.DATA_ENGINEER)


def render_auth() -> None:
    settings = get_settings()
    st.title("Intelligent Data Quality")
    st.caption("Sign in with your IDQ account to access datasets, quality workflows, pipelines, AI insights, and reports.")
    _first_account_notice(settings.allow_registration)

    if settings.allow_registration:
        mode = st.radio("Account action", ["Sign in", "Create account"], horizontal=True)
    else:
        mode = "Sign in"
        st.info("Registration is closed. Ask an administrator to create your account.")

    if mode == "Sign in":
        _login_form()
    else:
        _register_form()


def _first_account_notice(registration_open: bool) -> None:
    if not registration_open:
        return
    try:
        with session_scope() as session:
            count = session.scalar(select(func.count()).select_from(User)) or 0
    except OperationalError:
        return
    if count == 0:
        st.info("The first account becomes the administrator.")


def _login_form() -> None:
    with st.form("login"):
        email = st.text_input("Email", key="login_email")
        password = st.text_input("Password", type="password", key="login_password")
        submitted = st.form_submit_button("Sign in", type="primary")
    if not submitted:
        return
    try:
        _user, token = call_db(login, email, password)
    except DatabaseUnavailable as exc:
        st.error(str(exc))
        return
    except AuthError as exc:
        st.error(str(exc))
        return
    st.session_state["session_token"] = token
    st.rerun()


def _register_form() -> None:
    with st.form("register"):
        full_name = st.text_input("Full name", key="reg_name")
        username = st.text_input("Username", key="reg_username")
        email = st.text_input("Email", key="reg_email")
        password = st.text_input("Password", type="password", key="reg_password")
        role_label = st.selectbox("Role", [ROLE_LABELS[role] for role in _PUBLIC_ROLES], key="reg_role")
        submitted = st.form_submit_button("Create account", type="primary")
    if not submitted:
        return
    role = next(role for role in _PUBLIC_ROLES if ROLE_LABELS[role] == role_label)
    try:
        user = call_db(
            create_user,
            email=email,
            username=username,
            full_name=full_name,
            password=password,
            role=role,
        )
    except DatabaseUnavailable as exc:
        st.error(str(exc))
        return
    except AuthError as exc:
        st.error(str(exc))
        return
    try:
        _signed_in, token = call_db(login, email, password)
    except (DatabaseUnavailable, AuthError) as exc:
        st.success(f"Account created for {user.email}. Sign in to continue.")
        st.error(str(exc))
        return
    st.session_state["session_token"] = token
    st.rerun()
