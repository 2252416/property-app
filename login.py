import hashlib
import hmac
import os
import re
import secrets
import smtplib
import ssl
import time
from datetime import date
from email.message import EmailMessage

import psycopg
import streamlit as st
from streamlit.errors import StreamlitSecretNotFoundError


_PASSWORD_ITERATIONS = 600_000
_VERIFICATION_TTL_SECONDS = 600
_VERIFICATION_MAX_ATTEMPTS = 5


class _EmailDeliveryError(Exception):
    pass


def _get_setting(name: str, default: str = "") -> str:
    value = os.environ.get(name)
    if value:
        return value

    try:
        section = st.secrets.get("postgresql", {})
    except StreamlitSecretNotFoundError:
        return default

    secret_value = section.get(name, default)
    return secret_value if isinstance(secret_value, str) else default


def _get_email_setting(name: str, default: str = "") -> str:
    value = os.environ.get(name)
    if value:
        return value

    try:
        section = st.secrets.get("email", {})
    except StreamlitSecretNotFoundError:
        return default

    secret_value = section.get(name, default)
    return secret_value if isinstance(secret_value, str) else default


def _connect():
    return psycopg.connect(
        host=_get_setting("PGHOST"),
        dbname=_get_setting("PGDATABASE"),
        user=_get_setting("PGUSER"),
        password=_get_setting("PGPASSWORD"),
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
    required_settings = ("PGHOST", "PGDATABASE", "PGUSER", "PGPASSWORD")
    return [
        name for name in required_settings if not _get_setting(name)
    ]


def _missing_email_settings() -> list[str]:
    required_settings = ("SMTP_HOST", "SMTP_FROM")
    missing = [
        name for name in required_settings if not _get_email_setting(name)
    ]
    if bool(_get_email_setting("SMTP_USER")) != bool(
        _get_email_setting("SMTP_PASSWORD")
    ):
        missing.append(
            "SMTP_PASSWORD" if _get_email_setting("SMTP_USER") else "SMTP_USER"
        )
    return missing


def _send_verification_email(email: str, code: str) -> None:
    message = EmailMessage()
    message["Subject"] = "Your email verification code"
    message["From"] = _get_email_setting("SMTP_FROM")
    message["To"] = email
    message.set_content(
        f"Your email verification code is {code}.\n\n"
        "It expires in 10 minutes. If you did not request this code, "
        "you can ignore this email."
    )

    host = _get_email_setting("SMTP_HOST")
    port = int(_get_email_setting("SMTP_PORT", "587"))
    username = _get_email_setting("SMTP_USER")
    password = _get_email_setting("SMTP_PASSWORD")
    context = ssl.create_default_context()
    stage = "connecting"
    try:
        if port == 465:
            with smtplib.SMTP_SSL(
                host, port, timeout=10, context=context
            ) as server:
                if username:
                    stage = "authenticating"
                    server.login(username, password)
                stage = "sending"
                server.send_message(message)
        else:
            with smtplib.SMTP(host, port, timeout=10) as server:
                stage = "starting TLS"
                server.starttls(context=context)
                if username:
                    stage = "authenticating"
                    server.login(username, password)
                stage = "sending"
                server.send_message(message)
    except (OSError, smtplib.SMTPException) as error:
        raise _EmailDeliveryError(
            f"{stage} ({type(error).__name__}: {error})"
        ) from error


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
            "Login is unavailable until the database is configured: "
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
    pending = st.session_state.get("pending_registration")
    if pending:
        st.info(f"Enter the verification code sent to {pending['email']}.")
        with st.form("email_verification_form"):
            code = st.text_input("Email verification code", max_chars=6)
            submitted = st.form_submit_button("Verify email")

        if submitted:
            if time.time() >= pending["expires_at"]:
                st.session_state.pop("pending_registration", None)
                st.error("That verification code has expired. Please register again.")
                return

            pending["attempts"] += 1
            if not hmac.compare_digest(
                hashlib.sha256(code.strip().encode("utf-8")).hexdigest(),
                pending["code_hash"],
            ):
                if pending["attempts"] >= _VERIFICATION_MAX_ATTEMPTS:
                    st.session_state.pop("pending_registration", None)
                    st.error(
                        "Too many incorrect codes. Please submit the registration form again."
                    )
                else:
                    st.error("That verification code is incorrect.")
                return

            if missing_settings:
                st.error(
                    "Registration is unavailable until the database is configured: "
                    + ", ".join(missing_settings)
                )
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
                                pending["email"],
                                pending["phone_number"],
                                pending["password_hash"],
                                pending["birth_date"],
                                pending["sex"],
                            ),
                        )
            except psycopg.errors.UniqueViolation:
                st.session_state.pop("pending_registration", None)
                st.error("An account with that email already exists.")
                return
            except psycopg.Error as error:
                st.error(
                    "Registration failed because the account database rejected it: "
                    f"{error}"
                )
                return

            st.session_state.pop("pending_registration", None)
            st.session_state["authenticated_email"] = pending["email"]
            st.rerun()

        if st.button("Start registration again"):
            st.session_state.pop("pending_registration", None)
            st.rerun()
        return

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
            "Registration is unavailable until the database is configured: "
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

    missing_email_settings = _missing_email_settings()
    if missing_email_settings:
        st.error(
            "Email verification is unavailable until SMTP is configured: "
            + ", ".join(missing_email_settings)
        )
        return

    code = f"{secrets.randbelow(1_000_000):06d}"
    try:
        _send_verification_email(normalized_email, code)
    except _EmailDeliveryError as error:
        st.error(f"Could not send the verification email: {error}")
        return
    except ValueError as error:
        st.error(
            "Could not send the verification email because an SMTP setting "
            f"is invalid ({type(error).__name__})."
        )
        return

    st.session_state["pending_registration"] = {
        "email": normalized_email,
        "phone_number": phone_number,
        "password_hash": _hash_password(password),
        "birth_date": int(birth_date.strftime("%Y%m%d")),
        "sex": sex,
        "code_hash": hashlib.sha256(code.encode("utf-8")).hexdigest(),
        "expires_at": time.time() + _VERIFICATION_TTL_SECONDS,
        "attempts": 0,
    }
    st.success("A verification code has been sent to your email address.")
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
            "The database is not configured yet. The login and "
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

    if st.session_state.get("pending_registration"):
        st.subheader("Verify your email")
        _render_registration(missing_settings)
    elif accounts_exist is False:
        st.subheader("Create the first account")
        _render_registration(missing_settings)
    else:
        login_tab, register_tab = st.tabs(("Log in", "Register"))
        with login_tab:
            _render_login(missing_settings)
        with register_tab:
            _render_registration(missing_settings)

    st.stop()