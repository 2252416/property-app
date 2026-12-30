import os
import psycopg
import streamlit as st
from streamlit.errors import StreamlitSecretNotFoundError

from detail_table import render_sales_detail_table
from login import require_authentication


st.set_page_config(page_title="Property sales dashboard", layout="wide")
require_authentication()

try:
    secret_settings = st.secrets.get("postgresql", {})
except StreamlitSecretNotFoundError:
    secret_settings = {}


def get_setting(name: str, default: str = "") -> str:
    value = os.environ.get(name)
    if value:
        return value
    secret_value = secret_settings.get(name, default)
    return secret_value if isinstance(secret_value, str) else default


required_settings = ("PGHOST", "PGDATABASE", "PGUSER", "PGPASSWORD")
settings = {name: get_setting(name) for name in required_settings}
missing_settings = [name for name, value in settings.items() if not value]

if missing_settings:
    st.error(
        "Configure the following environment variables or Streamlit secrets: "
        + ", ".join(missing_settings)
    )
    st.stop()

try:
    with psycopg.connect(
        host=settings["PGHOST"],
        dbname=settings["PGDATABASE"],
        user=settings["PGUSER"],
        password=settings["PGPASSWORD"],
        sslmode=get_setting("PGSSLMODE", "require"),
        channel_binding=get_setting("PGCHANNELBINDING", "require"),
        connect_timeout=10,
    ) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION READ ONLY")
        render_sales_detail_table(connection)
except psycopg.Error as error:
    st.error(
        "PostgreSQL connection or query failed. Check the configured connection "
        f"settings and database permissions. Details: {error}"
    )
