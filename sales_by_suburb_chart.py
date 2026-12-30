import psycopg
import streamlit as st
from psycopg import sql


def render_sales_by_suburb_chart(
    connection: psycopg.Connection,
    selected_suburbs: list[str],
    selected_property_types: list[str],
) -> dict[str, int]:
    conditions = [sql.SQL("suburb IS NOT NULL")]
    parameters = []
    if selected_property_types:
        conditions.append(sql.SQL("property_type::text = ANY(%s)"))
        parameters.append(selected_property_types)
    if selected_suburbs:
        conditions.append(sql.SQL("suburb::text = ANY(%s)"))
        parameters.append(selected_suburbs)

    query = sql.SQL(
        """
        SELECT suburb::text, COUNT(*) AS sales_count
        FROM public.sale_detail
        WHERE {}
        GROUP BY suburb
        ORDER BY sales_count DESC, suburb
        """
    ).format(sql.SQL(" AND ").join(conditions))

    with connection.cursor() as cursor:
        cursor.execute(query, parameters)
        rows = [
            {"suburb": suburb, "sales_count": int(count)}
            for suburb, count in cursor.fetchall()
        ]

    st.subheader("Sales by suburb")
    st.caption(
        "Counts reflect the selected suburb and property type filters. "
        "Clear a filter to include all its values; the table row limit "
        "does not affect these counts."
    )
    if rows:
        st.bar_chart(
            rows,
            x="suburb",
            y="sales_count",
            horizontal=False,
            sort=False,
            height=min(800, max(400, len(rows) * 24)),
            x_label="Suburb",
            y_label="Sales",
        )
    else:
        st.info("No sales match the selected filters.")

    return {row["suburb"]: row["sales_count"] for row in rows}
