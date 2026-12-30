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

   Email verification uses Brevo's transactional email API. Create a Brevo
   account, add and verify a sender address in its sender settings, then create
   an API key. Configure the key and verified sender address:

   ```
   $ export BREVO_API_KEY="<brevo-api-key>"
   $ export BREVO_FROM="<verified-sender-address>"
   ```

   These settings can alternatively be placed under an `[email]` section in
   Streamlit secrets. `BREVO_FROM_NAME` is optional and defaults to
   `Account Verification`. Registration sends a six-digit code that expires
   after 10 minutes; the account is created only after the code is verified.

   The app defaults SSL and channel binding to `require` if those last two
   variables are omitted. For deployment, configure these as protected
   environment variables in the hosting platform.

3. Run the app

   ```
   $ uv run streamlit run streamlit_app.py
   ```

The dashboard displays sale records from `public.sale_detail`, with multi-select
filters for suburb and property type and selectable result columns. It displays
all matching rows, with both filters initially set to all available values.
The dashboard shows the available date range derived from the
`source_file` suffix. A stacked bar chart breaks down sales by suburb and
property type and follows
the selected suburb and property type filters; clearing a filter includes all
its values. The selected-suburb map sizes markers by the matching sale count.
The database role needs `SELECT` on `public.sale_detail`
and `SELECT`, `INSERT`, and `UPDATE` on `public.login_register` for account
registration and password resets.

The approximate suburb map uses the public OpenStreetMap Nominatim service only
after the user clicks **Locate selected suburbs**. It sends selected suburb
names, never full addresses, caches results for 30 days, and allows at most 10
suburbs per lookup. Nominatim limits use to one request per second and requires
OpenStreetMap attribution; see its
[usage policy](https://operations.osmfoundation.org/policies/nominatim/).
`NOMINATIM_SEARCH_URL` can be set to another compatible search endpoint if the
service needs to be changed.
