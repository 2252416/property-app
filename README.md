# 🎈 Blank app template

A simple Streamlit app template for you to modify!

[![Open in Streamlit](https://static.streamlit.io/badges/streamlit_badge_black_white.svg)](https://blank-app-template.streamlit.app/)

### How to run it on your own machine

Prerequisite: install `uv` if you don't already have it.

```
$ curl -LsSf https://astral.sh/uv/install.sh | sh
```

1. Sync the dependencies

   ```
   $ uv sync
   ```

2. Set the PostgreSQL connection variables in the same terminal where you will
   start Streamlit. Use the Neon host, database, username, and password from
   your Neon project; do not commit credentials to this repository.

   ```
   $ export PGHOST="<input-host>"
   $ export PGDATABASE="<input-database>"
   $ export PGUSER="<input-database-user>"
   $ export PGSSLMODE="require"
   $ export PGCHANNELBINDING="require"
   $ read -s -p "Neon database password: " PGPASSWORD; printf '\n'; export PGPASSWORD
   ```

   Email verification also requires an SMTP server. Configure its host, sender,
   and credentials in the same terminal (use your email provider's SMTP
   credentials or an app password):

   ```
   $ export SMTP_HOST="<smtp-host>"
   $ export SMTP_PORT="587"
   $ export SMTP_FROM="<verified-sender-address>"
   $ export SMTP_USER="<smtp-username>"
   $ read -s -p "SMTP password: " SMTP_PASSWORD; printf '\n'; export SMTP_PASSWORD
   ```

   `SMTP_USER` and `SMTP_PASSWORD` may both be omitted when the server does not
   require authentication. Port `587` uses STARTTLS; port `465` uses implicit
   TLS. These settings can alternatively be placed under an `[email]` section
   in Streamlit secrets. Registration sends a six-digit code that expires
   after 10 minutes; the account is created only after the code is verified.

   The app defaults SSL and channel binding to `require` if those last two
   variables are omitted. For deployment, configure these as protected
   environment variables in the hosting platform.

3. Run the app

   ```
   $ uv run streamlit run streamlit_app.py
   ```

The app lists accessible tables and views, lets you choose one, and displays up
to 5,000 rows. Use a database role with `SELECT` permissions only.
