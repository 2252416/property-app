import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from datetime import date
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import phonenumbers
import psycopg
import streamlit as st
from streamlit.errors import StreamlitSecretNotFoundError


_PASSWORD_ITERATIONS = 600_000
_VERIFICATION_TTL_SECONDS = 600
_VERIFICATION_MAX_ATTEMPTS = 5
_LOGGER = logging.getLogger(__name__)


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
    required_settings = ("BREVO_API_KEY", "BREVO_FROM")
    return [name for name in required_settings if not _get_email_setting(name)]


def _send_email_code(email: str, code: str, purpose: str) -> None:
    api_key = _get_email_setting("BREVO_API_KEY")
    sender = {
        "email": _get_email_setting("BREVO_FROM"),
        "name": _get_email_setting("BREVO_FROM_NAME", "Account Verification"),
    }
    payload = {
        "sender": sender,
        "to": [{"email": email}],
        "subject": f"Your {purpose} code",
        "textContent": (
            f"Your {purpose} code is {code}.\n\n"
            "It expires in 10 minutes. If you did not request this code, "
            "you can ignore this email."
        ),
    }
    request = Request(
        "https://api.brevo.com/v3/smtp/email",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "accept": "application/json",
            "api-key": api_key,
            "content-type": "application/json",
        },
        method="POST",
    )

    try:
        with urlopen(request, timeout=15) as response:
            if response.status not in (200, 201, 202):
                raise _EmailDeliveryError(
                    f"Brevo returned an unexpected HTTP status ({response.status})."
                )
    except HTTPError as error:
        detail = error.read(500).decode("utf-8", errors="replace").strip()
        raise _EmailDeliveryError(
            f"Brevo rejected the email (HTTP {error.code}): "
            f"{detail or error.reason}"
        ) from error
    except (TimeoutError, URLError, OSError) as error:
        raise _EmailDeliveryError(
            f"Brevo API request failed ({type(error).__name__}: {error})"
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


def _parse_birth_date(value: str) -> date:
    normalized = value.strip()
    if re.fullmatch(r"\d{8}", normalized):
        normalized = f"{normalized[:4]}-{normalized[4:6]}-{normalized[6:]}"
    return date.fromisoformat(normalized)


def _normalize_au_mobile_phone(value: str) -> str | None:
    try:
        phone_number = phonenumbers.parse(value, "AU")
    except phonenumbers.NumberParseException:
        return None

    if (
        phone_number.extension
        or not phonenumbers.is_valid_number_for_region(phone_number, "AU")
        or phonenumbers.number_type(phone_number) != phonenumbers.PhoneNumberType.MOBILE
    ):
        return None

    return phonenumbers.format_number(
        phone_number, phonenumbers.PhoneNumberFormat.E164
    )


def _render_password_reset(missing_settings: list[str]) -> None:
    if st.button("Back to login", key="password_reset_back"):
        st.session_state.pop("password_reset", None)
        st.session_state.pop("password_reset_active", None)
        st.rerun()

    reset_error = st.session_state.pop("password_reset_error", None)
    if reset_error:
        st.error(reset_error)

    reset = st.session_state.get("password_reset")
    if reset is None:
        st.subheader("Reset password")
        with st.form("password_reset_request_form"):
            email = st.text_input("Account email")
            submitted = st.form_submit_button("Send reset code")

        if not submitted:
            return

        normalized_email = email.strip().lower()
        if (
            len(normalized_email) > 300
            or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", normalized_email)
        ):
            st.error("Enter a valid email address.")
            return
        if missing_settings:
            st.error(
                "Password reset is unavailable until the database is configured: "
                + ", ".join(missing_settings)
            )
            return
        missing_email_settings = _missing_email_settings()
        if missing_email_settings:
            st.error(
                "Password reset email is unavailable until Brevo is configured: "
                + ", ".join(missing_email_settings)
            )
            return

        try:
            with _connect() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        """
                        SELECT email
                        FROM public.login_register
                        WHERE lower(email) = %s
                        """,
                        (normalized_email,),
                    )
                    account = cursor.fetchone()
        except psycopg.Error as error:
            st.error(
                "Password reset failed because the account database is unavailable: "
                f"{error}"
            )
            return

        code = f"{secrets.randbelow(1_000_000):06d}"
        account_exists = account is not None
        if account_exists:
            try:
                _send_email_code(normalized_email, code, "password reset")
            except _EmailDeliveryError:
                _LOGGER.exception("Could not send a password reset email.")
                account_exists = False

        st.session_state["password_reset"] = {
            "email": normalized_email,
            "code_hash": hashlib.sha256(code.encode("utf-8")).hexdigest(),
            "expires_at": time.time() + _VERIFICATION_TTL_SECONDS,
            "attempts": 0,
            "account_exists": account_exists,
            "verified": False,
        }
        st.rerun()
        return

    if time.time() >= reset["expires_at"]:
        st.session_state.pop("password_reset", None)
        st.session_state["password_reset_error"] = (
            "The reset code is invalid or expired. Request a new code."
        )
        st.rerun()
        return

    if not reset["verified"]:
        st.info(
            "If an account exists for that email, a password reset code has been sent."
        )
        with st.form("password_reset_code_form"):
            code = st.text_input("Password reset code", max_chars=6)
            submitted = st.form_submit_button("Verify code")

        if not submitted:
            return

        reset["attempts"] += 1
        code_matches = hmac.compare_digest(
            hashlib.sha256(code.strip().encode("utf-8")).hexdigest(),
            reset["code_hash"],
        )
        if not reset["account_exists"] or not code_matches:
            if reset["attempts"] >= _VERIFICATION_MAX_ATTEMPTS:
                st.session_state.pop("password_reset", None)
                st.session_state["password_reset_error"] = (
                    "The reset code is invalid or expired. Request a new code."
                )
                st.rerun()
                return
            st.error("The reset code is invalid or expired.")
            return

        reset["verified"] = True
        st.rerun()
        return

    st.info("Choose a new password.")
    with st.form("password_reset_new_password_form"):
        new_password = st.text_input("New password", type="password")
        confirm_password = st.text_input(
            "Confirm new password", type="password"
        )
        submitted = st.form_submit_button("Reset password")

    if not submitted:
        return
    if not 12 <= len(new_password) <= 500:
        st.error("Password must be between 12 and 500 characters.")
        return
    if new_password != confirm_password:
        st.error("Passwords do not match.")
        return
    if missing_settings:
        st.error(
            "Password reset is unavailable until the database is configured: "
            + ", ".join(missing_settings)
        )
        return

    try:
        with _connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE public.login_register
                    SET password = %s
                    WHERE lower(email) = %s
                    RETURNING email
                    """,
                    (_hash_password(new_password), reset["email"]),
                )
                account = cursor.fetchone()
    except psycopg.Error as error:
        st.error(
            "Password reset failed because the account database rejected it: "
            f"{error}"
        )
        return

    if not account:
        st.session_state.pop("password_reset", None)
        st.session_state["password_reset_error"] = (
            "The reset code is invalid or expired. Request a new code."
        )
        st.rerun()
        return

    st.session_state.pop("password_reset", None)
    st.session_state.pop("password_reset_active", None)
    st.session_state["password_reset_success"] = True
    st.rerun()


def _render_login(missing_settings: list[str]) -> None:
    if st.session_state.pop("password_reset_success", False):
        st.success("Your password has been reset. You can now log in.")

    if st.session_state.get("password_reset_active"):
        _render_password_reset(missing_settings)
        return

    with st.form("login_form"):
        email = st.text_input("Username (email)")
        password = st.text_input("Password", type="password")
        submitted = st.form_submit_button("Log in")

    if st.button("Forgot password?", key="forgot_password"):
        st.session_state["password_reset_active"] = True
        st.rerun()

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
        phone_number = st.text_input(
            "Australian mobile number",
            placeholder="0412 345 678",
            help="Enter a valid Australian mobile number; it will be stored in +61 format.",
        )
        birth_date_text = st.text_input(
            "Birth date (YYYYMMDD)", placeholder="20000131"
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
    phone_number = _normalize_au_mobile_phone(phone_number.strip())
    if (
        len(normalized_email) > 300
        or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", normalized_email)
    ):
        st.error("Enter a valid email address (maximum 300 characters).")
        return
    if not phone_number:
        st.error(
            "Enter a valid Australian mobile number, such as 0412 345 678 "
            "or +61 412 345 678."
        )
        return
    try:
        birth_date = _parse_birth_date(birth_date_text)
    except ValueError:
        st.error("Enter a valid birth date, for example 20000131.")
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
            "Email verification is unavailable until Brevo is configured: "
            + ", ".join(missing_email_settings)
        )
        return

    code = f"{secrets.randbelow(1_000_000):06d}"
    try:
        _send_email_code(normalized_email, code, "email verification")
    except _EmailDeliveryError as error:
        st.error(f"Could not send the verification email: {error}")
        return

    st.session_state["pending_registration"] = {
        "email": normalized_email,
        "phone_number": phone_number,
        "password_hash": _hash_password(password),
        "birth_date": birth_date,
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