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
from sales_filters import SalesFilters, build_where

DETAIL_ROW_LIMIT = 5_000
FINDER_MEDIAN_CAP = 950_000
FINDER_MIN_SALES = 50
FINDER_ROW_LIMIT = 100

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
    st.title("Property sales dashboard")
    st.caption(
        "Filter sale records by suburb, property type, contract date and "
        "price. Leave a filter empty to include everything."
    )

    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT
                MIN(contract_date), MAX(contract_date),
                MIN(purchase_price), MAX(purchase_price)
            FROM public.sale_detail
            """
        )
        min_date, max_date, min_price, max_price = cursor.fetchone()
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

    if min_date is not None and max_date is not None:
        st.markdown(f"**Data range:** {min_date:%d %b %Y} – {max_date:%d %b %Y}")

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
        date_range = ()
        if min_date is not None and max_date is not None:
            date_range = st.date_input(
                "Contract date",
                value=(min_date, max_date),
                min_value=min_date,
                max_value=max_date,
                help="Sales with no contract date are excluded.",
            )
        price_floor = int(min_price or 0)
        # Cap the slider so a handful of huge outliers do not make it
        # unusable; leaving it at the cap means "no upper limit".
        price_ceiling = min(int(max_price or 0), 20_000_000)
        price_min, price_max = price_floor, price_ceiling
        if price_ceiling > price_floor:
            price_min, price_max = st.slider(
                "Purchase price ($)",
                min_value=price_floor,
                max_value=price_ceiling,
                value=(price_floor, price_ceiling),
                step=10_000,
                format="$%d",
                help=(
                    "Sales with no recorded price are excluded only while "
                    "you narrow this range. The top of the slider means "
                    "no upper limit."
                ),
            )
        selected_columns = st.multiselect(
            "Columns to display",
            columns,
            default=list(columns),
            format_func=lambda c: COLUMN_LABELS[c],
        )

    if not selected_columns:
        st.info("Select at least one column to display.")
        return

    # Normalise the widgets into filters. Bounds left at the data
    # extremes become None so NULL dates/prices are not silently dropped
    # by a filter the user never touched.
    date_from = date_to = None
    if isinstance(date_range, (tuple, list)) and date_range:
        start = date_range[0]
        end = date_range[-1]
        date_from = start if start > min_date else None
        date_to = end if end < max_date else None
    filters = SalesFilters(
        suburbs=selected_suburbs,
        property_types=selected_property_types,
        date_from=date_from,
        date_to=date_to,
        price_min=price_min if price_min > price_floor else None,
        price_max=price_max if price_max < price_ceiling else None,
    )
    where, params = build_where(filters)

    total = _render_kpis(connection, where, params)
    _render_monthly_trend(connection, where, params)
    _render_suburb_finder(
        connection,
        filters,
        period_start=date_from or min_date,
        period_end=date_to or max_date,
    )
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
                "month": r["month"].isoformat(),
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
        x=alt.X("month:T", title="Contract month")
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
    *,
    period_start: date | None,
    period_end: date | None,
) -> None:
    st.subheader("Suburb finder — median under $950,000")
    st.caption(
        f"Suburbs with a median price of {_money(FINDER_MEDIAN_CAP)} or "
        f"less and at least {FINDER_MIN_SALES} sales in the selected "
        "period, ranked by sales volume. Respects the property type, "
        "date and price filters; ignores the suburb filter so suburbs "
        "can be compared. Price change compares the median of the "
        "second half of the period with the first half."
    )
    # The finder ignores the suburb selection by design.
    # Positional params cannot mix with named ones in a single psycopg
    # call, so bind everything by name here.
    if period_start and period_end:
        midpoint = period_start + (period_end - period_start) / 2
    else:
        midpoint = date.today()

    named_where, named_params = build_where(
        filters, include_suburb=False, named=True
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
        HAVING COUNT(*) >= %(min_sales)s
           AND percentile_cont(0.5) WITHIN GROUP (ORDER BY purchase_price)
               <= %(median_cap)s
        ORDER BY sales DESC, suburb
        LIMIT %(row_limit)s
        """
    ).format(where=named_where)
    named_params.update(
        midpoint=midpoint,
        min_sales=FINDER_MIN_SALES,
        median_cap=FINDER_MEDIAN_CAP,
        row_limit=FINDER_ROW_LIMIT,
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
            "sales": st.column_config.NumberColumn("Sales", format=",d"),
            "median_price": st.column_config.NumberColumn(
                "Median price", format="$%,.0f"
            ),
            "price_change": st.column_config.NumberColumn(
                "Median change (2nd vs 1st half)", format="percent"
            ),
        },
    )
    if len(display) == FINDER_ROW_LIMIT:
        st.caption(
            f"Showing the top {FINDER_ROW_LIMIT} suburbs by sales volume; "
            "more may qualify."
        )


def _render_detail(connection, where, params, selected_columns, total) -> None:
    st.subheader("Sale records")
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
