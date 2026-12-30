import psycopg
import streamlit as st
from psycopg import sql
from psycopg.rows import dict_row

from property_map import render_property_map
from sales_by_suburb_chart import render_sales_by_suburb_chart


def render_sales_detail_table(connection: psycopg.Connection) -> None:
    st.title("Property sales dashboard")
    st.caption(
        "Filter sale records by suburb and property type, and choose which "
        "columns to display."
    )

    with connection.cursor() as cursor:
        cursor.execute(
            r"""
            SELECT
                MIN(to_date(substring(source_file FROM '(\d{8})\.DAT$'),'DDMMYYYY')),
                MAX(to_date(substring(source_file FROM '(\d{8})\.DAT$'),'DDMMYYYY'))
            FROM public.sale_detail
            """
        )
        earliest_date, latest_date = cursor.fetchone()
        cursor.execute(
            r"""
            SELECT DISTINCT suburb::text
            FROM public.sale_detail
            WHERE suburb IS NOT NULL
            ORDER BY 1
            """
        )
        suburbs = [row[0] for row in cursor.fetchall()]
        cursor.execute(
            r"""
            SELECT DISTINCT property_type::text
            FROM public.sale_detail
            WHERE property_type IS NOT NULL
            ORDER BY 1
            """
        )
        property_types = [row[0] for row in cursor.fetchall()]

    if earliest_date is not None and latest_date is not None:
        st.markdown(
            "**Data range:** "
            f"{earliest_date:%d %b %Y} – {latest_date:%d %b %Y}"
        )
    else:
        st.info("No source-file date range is available.")

    columns = (
        "contract_date",
        "purchase_price",
        "property_type",
        "street_name",
        "suburb",
        "full_address",
    )
    with st.sidebar:
        st.header("Filters")
        selected_suburbs = st.multiselect(
            "Suburb",
            suburbs,
            default=suburbs,
            help="Selected suburbs are combined with OR. Clear to include all suburbs.",
        )
        selected_property_types = st.multiselect(
            "Property type",
            property_types,
            default=property_types,
            help=(
                "Selected property types are combined with OR. "
                "Clear to include all property types."
            ),
        )
        selected_columns = st.multiselect(
            "Columns to display",
            columns,
            default=list(columns),
        )

    if not selected_columns:
        st.info("Select at least one column to display.")
        return

    suburb_filter = (
        selected_suburbs
        if selected_suburbs and set(selected_suburbs) != set(suburbs)
        else []
    )
    property_type_filter = (
        selected_property_types
        if selected_property_types
        and set(selected_property_types) != set(property_types)
        else []
    )

    query = sql.SQL("SELECT {} FROM {}").format(
        sql.SQL(", ").join(sql.Identifier(column) for column in selected_columns),
        sql.Identifier("public", "sale_detail"),
    )
    conditions = []
    parameters = []
    if suburb_filter:
        conditions.append(sql.SQL("suburb::text = ANY(%s)"))
        parameters.append(suburb_filter)
    if property_type_filter:
        conditions.append(sql.SQL("property_type::text = ANY(%s)"))
        parameters.append(property_type_filter)
    if conditions:
        query += sql.SQL(" WHERE ") + sql.SQL(" AND ").join(conditions)
    query += sql.SQL(" ORDER BY contract_date DESC NULLS LAST")

    with connection.cursor(row_factory=dict_row) as cursor:
        cursor.execute(query, parameters)
        rows = cursor.fetchall()

    st.caption(
        "Multiple selected values within a filter match any selected "
        "value; the suburb and property type filters are combined."
    )
    st.caption(f"Showing all {len(rows)} matching row(s).")
    sales_by_suburb = render_sales_by_suburb_chart(
        connection, suburb_filter, property_type_filter
    )
    render_property_map(connection, suburb_filter, property_type_filter)
    if not rows:
        st.info("No sale records match the selected filters.")
    st.dataframe(
        rows,
        width="stretch",
        hide_index=True,
        column_config={
            "contract_date": st.column_config.DateColumn(width="small"),
            "purchase_price": st.column_config.NumberColumn(
                width="small", format="$%,.0f"
            ),
            "property_type": st.column_config.TextColumn(width="small"),
            "street_name": st.column_config.TextColumn(width="medium"),
            "suburb": st.column_config.TextColumn(width="small"),
            "full_address": st.column_config.TextColumn(width="large"),
        },
    )
