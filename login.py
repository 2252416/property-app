import hashlib
import hmac
import os
import re
import secrets
from datetime import date

import psycopg
import streamlit as st
from streamlit.errors import StreamlitSecretNotFoundError


_PASSWORD_ITERATIONS = 600_000


def _get_setting(name: str, default: str = "", *, auth: bool = False) -> str:
    env_name = f"AUTH_{name}" if auth else name
    value = os.environ.get(env_name)
    if value:
        return value

    section_name = "postgresql_auth" if auth else "postgresql"
    try:
        section = st.secrets.get(section_name, {})
    except StreamlitSecretNotFoundError:
        return default

    secret_value = section.get(name, default)
    return secret_value if isinstance(secret_value, str) else default


def _connect():
    return psycopg.connect(
        host=_get_setting("PGHOST"),
        dbname=_get_setting("PGDATABASE"),
        user=_get_setting("PGUSER", auth=True),
        password=_get_setting("PGPASSWORD", auth=True),
        sslmode=_get_setting("PGSSLMODE", "require"),
        channel_binding=_get_setting("PGCHANNELBINDING", "require"),
        connect_timeout=10,
    )


def _has_accounts() -> bool:
    with _connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT EXISTS (SELECT 1 FROM public.login_register)"
            )
            result = cursor.fetchone()
            return bool(result and result[0])


def _missing_auth_settings() -> list[str]:
    required_settings = (
        ("PGHOST", False),
        ("PGDATABASE", False),
        ("PGUSER", True),
        ("PGPASSWORD", True),
    )
    return [
        f"AUTH_{name}" if auth else name
        for name, auth in required_settings
        if not _get_setting(name, auth=auth)
    ]


def _hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, _PASSWORD_ITERATIONS
    )
    return f"pbkdf2_sha256${_PASSWORD_ITERATIONS}${salt.hex()}${digest.hex()}"


def _verify_password(password: str, stored_hash: object) -> bool:
    if not isinstance(stored_hash, str):
        return False

    try:
        algorithm, rounds_text, salt_text, digest_text = stored_hash.split("$")
        rounds = int(rounds_text)
        salt = bytes.fromhex(salt_text)
        expected_digest = bytes.fromhex(digest_text)
    except (ValueError, TypeError):
        return False

    if algorithm != "pbkdf2_sha256" or not 100_000 <= rounds <= 1_000_000:
        return False

    actual_digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, rounds
    )
    return hmac.compare_digest(actual_digest, expected_digest)


def _render_login(missing_settings: list[str]) -> None:
    with st.form("login_form"):
        email = st.text_input("Username (email)")
        password = st.text_input("Password", type="password")
        submitted = st.form_submit_button("Log in")

    if not submitted:
        return
    if missing_settings:
        st.error(
            "Login is unavailable until the auth database is configured: "
            + ", ".join(missing_settings)
        )
        return

    normalized_email = email.strip().lower()
    try:
        with _connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT email, password
                    FROM public.login_register
                    WHERE lower(email) = %s
                    """,
                    (normalized_email,),
                )
                account = cursor.fetchone()
    except psycopg.Error as error:
        st.error(f"Login failed because the account database is unavailable: {error}")
        return

    if account and _verify_password(password, account[1]):
        st.session_state["authenticated_email"] = account[0]
        st.rerun()

    st.error("Email or password is incorrect.")


def _render_registration(missing_settings: list[str]) -> None:
    with st.form("registration_form"):
        email = st.text_input("Email")
        phone_number = st.text_input("Phone number")
        birth_date_text = st.text_input(
            "Birth date (YYYY-MM-DD)", placeholder="2000-01-31"
        )
        sex = st.selectbox("Sex", ("M", "F", "X"))
        password = st.text_input("Password", type="password")
        confirm_password = st.text_input("Confirm password", type="password")
        submitted = st.form_submit_button("Register")

    if not submitted:
        return
    if missing_settings:
        st.error(
            "Registration is unavailable until the auth database is configured: "
            + ", ".join(missing_settings)
        )
        return

    normalized_email = email.strip().lower()
    phone_number = phone_number.strip()
    if (
        len(normalized_email) > 300
        or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", normalized_email)
    ):
        st.error("Enter a valid email address (maximum 300 characters).")
        return
    if not phone_number or len(phone_number) > 20:
        st.error("Enter a phone number of at most 20 characters.")
        return
    try:
        birth_date = date.fromisoformat(birth_date_text.strip())
    except ValueError:
        st.error("Enter a valid birth date in YYYY-MM-DD format.")
        return
    if birth_date.year < 1000:
        st.error("Birth date must have a four-digit year.")
        return
    if birth_date > date.today():
        st.error("Birth date cannot be in the future.")
        return
    if not 12 <= len(password) <= 500:
        st.error("Password must be between 12 and 500 characters.")
        return
    if password != confirm_password:
        st.error("Passwords do not match.")
        return

    try:
        with _connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO public.login_register
                        (email, phone_number, password, birth_date, sex)
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (
                        normalized_email,
                        phone_number,
                        _hash_password(password),
                        int(birth_date.strftime("%Y%m%d")),
                        sex,
                    ),
                )
    except psycopg.errors.UniqueViolation:
        st.error("An account with that email already exists.")
        return
    except psycopg.Error as error:
        st.error(f"Registration failed because the account database rejected it: {error}")
        return

    st.session_state["authenticated_email"] = normalized_email
    st.rerun()


def require_authentication() -> None:
    authenticated_email = st.session_state.get("authenticated_email")
    if authenticated_email:
        st.sidebar.caption(f"Signed in as {authenticated_email}")
        if st.sidebar.button("Log out"):
            st.session_state.pop("authenticated_email", None)
            st.rerun()
        return

    missing_settings = _missing_auth_settings()
    accounts_exist: bool | None = None
    lookup_error: psycopg.Error | None = None

    if missing_settings:
        st.title("Log in or register")
        st.warning(
            "The account database is not configured yet. The login and "
            "registration forms are available, but submissions need: "
            + ", ".join(missing_settings)
        )
    else:
        st.title("Log in or register")
        try:
            accounts_exist = _has_accounts()
        except psycopg.Error as error:
            lookup_error = error

    if lookup_error:
        st.warning(
            "Could not check for existing accounts. The forms are shown anyway. "
            f"Database details: {lookup_error}"
        )

    if accounts_exist is False:
        st.subheader("Create the first account")
        _render_registration(missing_settings)
    else:
        login_tab, register_tab = st.tabs(("Log in", "Register"))
        with login_tab:
            _render_login(missing_settings)
        with register_tab:
            _render_registration(missing_settings)

    st.stop()