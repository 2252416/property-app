import csv
import io
from datetime import date

import altair as alt
import psycopg
import streamlit as st
from psycopg import sql
from psycopg.rows import dict_row

from property_map import render_property_map
from sales_by_suburb_chart import render_sales_by_suburb_chart
from sales_filters import DATA_START_DATE, SalesFilters, build_where

DETAIL_ROW_LIMIT = 5_000

COLUMN_LABELS = {
    "contract_date": "Contract date",
    "purchase_price": "Purchase price",
    "property_type": "Property type",
    "street_name": "Street",
    "suburb": "Suburb",
    "full_address": "Full address",
}


def _money(value) -> str:
    return "—" if value is None else f"${float(value):,.0f}"


def render_sales_detail_table(connection: psycopg.Connection) -> None:
    st.title("NSW Property Sales Dashboard")
    st.caption(
        "Filter sale records by suburb and property type. "
        "Leave a filter empty to include everything."
    )

    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT DISTINCT suburb::text FROM public.sale_detail
            WHERE suburb IS NOT NULL ORDER BY 1
            """
        )
        suburbs = [row[0] for row in cursor.fetchall()]
        cursor.execute(
            """
            SELECT DISTINCT property_type::text FROM public.sale_detail
            WHERE property_type IS NOT NULL ORDER BY 1
            """
        )
        property_types = [row[0] for row in cursor.fetchall()]

    columns = tuple(COLUMN_LABELS)
    with st.sidebar:
        st.header("Filters")
        selected_suburbs = st.multiselect(
            "Suburb",
            suburbs,
            default=[],
            placeholder="All suburbs — start typing to pick some",
            help="Empty means all suburbs. Picked suburbs match any of them.",
        )
        selected_property_types = st.multiselect(
            "Property type",
            property_types,
            default=[],
            placeholder="All property types",
            help="Empty means all property types.",
        )
    selected_columns = list(columns)

    filters = SalesFilters(
        suburbs=selected_suburbs,
        property_types=selected_property_types,
    )
    where, params = build_where(filters)

    # Sync detail-table selection into session state before the map renders.
    _sync_detail_selection()

    total = _render_kpis(connection, where, params)
    _render_monthly_trend(connection, where, params)
    _render_suburb_finder(connection, filters)
    render_sales_by_suburb_chart(connection, where, params)
    render_property_map(connection, where, params)
    _render_detail(connection, where, params, selected_columns, total)


def _render_kpis(connection, where, params) -> int:
    query = sql.SQL(
        """
        SELECT
            COUNT(*) AS sales,
            percentile_cont(0.5) WITHIN GROUP (ORDER BY purchase_price)
                AS median_all,
            percentile_cont(0.5) WITHIN GROUP (ORDER BY purchase_price)
                FILTER (WHERE property_type::text = 'House') AS median_house,
            percentile_cont(0.5) WITHIN GROUP (ORDER BY purchase_price)
                FILTER (WHERE property_type::text = 'Townhouse/villa')
                AS median_townhouse
        FROM public.sale_detail
        WHERE {}
        """
    ).format(where)
    with connection.cursor(row_factory=dict_row) as cursor:
        cursor.execute(query, params)
        row = cursor.fetchone()

    cols = st.columns(4)
    cols[0].metric("Matching sales", f"{row['sales']:,}")
    cols[1].metric("Median price (all types)", _money(row["median_all"]))
    cols[2].metric("Median House price", _money(row["median_house"]))
    cols[3].metric(
        "Median Townhouse/villa price", _money(row["median_townhouse"])
    )
    st.caption(
        "Medians ignore sales with no recorded price. House and "
        "Townhouse/villa medians are within the current filters."
    )
    return int(row["sales"])


def _render_monthly_trend(connection, where, params) -> None:
    st.subheader("Monthly trend")
    query = sql.SQL(
        """
        SELECT
            date_trunc('month', contract_date)::date AS month,
            COUNT(*) AS sales,
            percentile_cont(0.5) WITHIN GROUP (ORDER BY purchase_price)
                AS median_price
        FROM public.sale_detail
        WHERE {} AND contract_date IS NOT NULL
        GROUP BY 1
        ORDER BY 1
        """
    ).format(where)
    with connection.cursor(row_factory=dict_row) as cursor:
        cursor.execute(query, params)
        rows = [
            {
                "month": r["month"].strftime("%Y-%m-%dT00:00:00"),
                "sales": int(r["sales"]),
                "median_price": (
                    float(r["median_price"])
                    if r["median_price"] is not None
                    else None
                ),
            }
            for r in cursor.fetchall()
        ]
    if not rows:
        st.info("No dated sales match the selected filters.")
        return

    base = alt.Chart(alt.Data(values=rows)).encode(
        x=alt.X(
            "month:T",
            title="Contract month",
            axis=alt.Axis(format="%b %Y", labelAngle=-45),
            timeUnit="yearmonth",
        )
    )
    bars = base.mark_bar(opacity=0.35).encode(
        y=alt.Y("sales:Q", title="Sales per month"),
        tooltip=[
            alt.Tooltip("month:T", title="Month", format="%b %Y"),
            alt.Tooltip("sales:Q", title="Sales", format=",d"),
            alt.Tooltip(
                "median_price:Q", title="Median price", format="$,.0f"
            ),
        ],
    )
    line = base.mark_line(point=True, color="#f47230").encode(
        y=alt.Y(
            "median_price:Q",
            title="Median price ($)",
            axis=alt.Axis(format="$,.0f"),
        )
    )
    st.altair_chart(
        alt.layer(bars, line).resolve_scale(y="independent"),
        width="stretch",
    )
    st.caption(
        "Bars: sales per month (left axis). Orange line: median price "
        "(right axis). The most recent month may be incomplete."
    )


def _render_suburb_finder(
    connection,
    filters: SalesFilters,
) -> None:
    st.subheader("Suburb Median Price Overview")
    st.caption(
        "Suburbs ranked by sales volume. Respects suburb and property type "
        "filters. Price change compares the median of the second half of "
        "the period with the first half."
    )
    midpoint = DATA_START_DATE + (date.today() - DATA_START_DATE) / 2

    named_where, named_params = build_where(
        filters, named=True
    )
    query = sql.SQL(
        """
        SELECT
            suburb::text AS suburb,
            COUNT(*) AS sales,
            percentile_cont(0.5) WITHIN GROUP (ORDER BY purchase_price)
                AS median_price,
            percentile_cont(0.5) WITHIN GROUP (ORDER BY purchase_price)
                FILTER (WHERE contract_date < %(midpoint)s)
                AS median_first_half,
            percentile_cont(0.5) WITHIN GROUP (ORDER BY purchase_price)
                FILTER (WHERE contract_date >= %(midpoint)s)
                AS median_second_half
        FROM public.sale_detail
        WHERE {where} AND suburb IS NOT NULL
        GROUP BY suburb::text
        having count(*)>30
        ORDER BY sales DESC, suburb
        """
    ).format(where=named_where)
    named_params.update(
        midpoint=midpoint,
    )
    with connection.cursor(row_factory=dict_row) as cursor:
        cursor.execute(query, named_params)
        rows = cursor.fetchall()

    if not rows:
        st.info(
            "No suburb meets the finder criteria under the current "
            "filters. Try widening the date or price range."
        )
        return

    display = []
    for r in rows:
        first, second = r["median_first_half"], r["median_second_half"]
        change = (
            (float(second) / float(first) - 1)
            if first and second
            else None
        )
        display.append(
            {
                "suburb": r["suburb"],
                "sales": int(r["sales"]),
                "median_price": float(r["median_price"]),
                "price_change": change,
            }
        )
    st.dataframe(
        display,
        hide_index=True,
        width="stretch",
        column_config={
            "suburb": "Suburb",
            "sales": st.column_config.NumberColumn("Sales", format="%d"),
            "median_price": st.column_config.NumberColumn(
                "Median price", format="$%,.0f"
            ),
            "price_change": st.column_config.NumberColumn(
                "Median change (2nd vs 1st half)", format="percent"
            ),
        },
    )



def _render_detail(connection, where, params, selected_columns, total) -> None:
    st.subheader("Individual Sale Records")
    query = sql.SQL(
        "SELECT {} FROM public.sale_detail WHERE {} "
        "ORDER BY contract_date DESC NULLS LAST LIMIT %s"
    ).format(
        sql.SQL(", ").join(sql.Identifier(c) for c in selected_columns),
        where,
    )
    with connection.cursor(row_factory=dict_row) as cursor:
        cursor.execute(query, [*params, DETAIL_ROW_LIMIT])
        rows = cursor.fetchall()

    # Store the rows so the on_select callback can look up the address.
    st.session_state["_detail_rows"] = rows

    if total > len(rows):
        st.caption(
            f"Showing the latest {len(rows):,} of {total:,} matching "
            "sales. Narrow the filters to see the rest; the KPIs, "
            "charts and finder above always use all matching sales."
        )
    else:
        st.caption(f"Showing all {total:,} matching sales.")
    if not rows:
        st.info("No sale records match the selected filters.")
        return

    st.dataframe(
        rows,
        width="stretch",
        hide_index=True,
        on_select="rerun",
        selection_mode="single-row",
        key="sale_detail_table",
        column_config={
            "contract_date": st.column_config.DateColumn(
                COLUMN_LABELS["contract_date"], format="D MMM YYYY"
            ),
            "purchase_price": st.column_config.NumberColumn(
                COLUMN_LABELS["purchase_price"], format="$%,.0f"
            ),
            "property_type": st.column_config.TextColumn(
                COLUMN_LABELS["property_type"]
            ),
            "street_name": st.column_config.TextColumn(
                COLUMN_LABELS["street_name"]
            ),
            "suburb": st.column_config.TextColumn(COLUMN_LABELS["suburb"]),
            "full_address": st.column_config.TextColumn(
                COLUMN_LABELS["full_address"]
            ),
        },
    )

    buffer = io.StringIO()
    writer = csv.DictWriter(
        buffer,
        fieldnames=[COLUMN_LABELS[c] for c in selected_columns],
        extrasaction="ignore",
    )
    writer.writeheader()
    for row in rows:
        writer.writerow(
            {COLUMN_LABELS[c]: row.get(c) for c in selected_columns}
        )
    st.download_button(
        f"Download these {len(rows):,} rows as CSV"
        + (" (latest only — narrow filters for the rest)"
           if total > len(rows) else ""),
        data=buffer.getvalue(),
        file_name="property_sales.csv",
        mime="text/csv",
    )


def _sync_detail_selection() -> None:
    """Read the detail-table widget state (from the previous rerun) and
    set ``selected_sale_address`` in session state so the map can use it."""
    widget_state = st.session_state.get("sale_detail_table")
    rows = st.session_state.get("_detail_rows", [])
    selected_indices = (
        widget_state.selection.rows
        if widget_state and hasattr(widget_state, "selection")
        else []
    )
    if selected_indices and rows:
        sel = rows[selected_indices[0]]
        addr = " ".join(str(sel.get("full_address", "")).split())
        sub = " ".join(str(sel.get("suburb", "")).split())
        st.session_state["selected_sale_address"] = (addr, sub)
    else:
        st.session_state.pop("selected_sale_address", None)
