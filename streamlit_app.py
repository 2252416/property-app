import os

import psycopg
import streamlit as st
from psycopg import sql
from psycopg.rows import dict_row


st.title("Property database")
st.caption("Browse database tables with read-only access.")

required_settings = ("PGHOST", "PGDATABASE", "PGUSER", "PGPASSWORD")
settings = {name: os.environ.get(name, "") for name in required_settings}
missing_settings = [name for name, value in settings.items() if not value]

if missing_settings:
    st.error(
        "Set the following environment variables before starting the app: "
        + ", ".join(missing_settings)
    )
    st.stop()

try:
    with psycopg.connect(
        host=settings["PGHOST"],
        dbname=settings["PGDATABASE"],
        user=settings["PGUSER"],
        password=settings["PGPASSWORD"],
        sslmode=os.environ.get("PGSSLMODE", "require"),
        channel_binding=os.environ.get("PGCHANNELBINDING", "require"),
        connect_timeout=10,
    ) as connection:
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute("SET TRANSACTION READ ONLY")
            cursor.execute(
                """
                SELECT table_schema, table_name
                FROM information_schema.tables
                WHERE table_type IN ('BASE TABLE', 'VIEW')
                  AND table_schema <> 'information_schema'
                  AND left(table_schema, 3) <> 'pg_'
                ORDER BY table_schema, table_name
                """
            )
            tables = cursor.fetchall()

        if not tables:
            st.info("No accessible tables or views were found.")
        else:
            selected_table = st.selectbox(
                "Choose a table",
                tables,
                format_func=lambda table: (
                    f"{table['table_schema']}.{table['table_name']}"
                ),
            )
            row_limit = st.selectbox("Maximum rows", (100, 500, 1000, 5000))

            query = sql.SQL("SELECT * FROM {}.{} LIMIT %s").format(
                sql.Identifier(selected_table["table_schema"]),
                sql.Identifier(selected_table["table_name"]),
            )
            with connection.cursor(row_factory=dict_row) as cursor:
                cursor.execute(query, (row_limit,))
                rows = cursor.fetchall()

            st.caption(f"Showing {len(rows)} row(s), maximum {row_limit}.")
            st.dataframe(rows, use_container_width=True)
except psycopg.Error as error:
    st.error(
        "PostgreSQL connection or query failed. Check the configured connection "
        f"settings and database permissions. Details: {error}"
    )
