import psycopg
import streamlit as st


def render_house_sales_chart(
    connection: psycopg.Connection,
    property_type_parameters: tuple[str, ...],
) -> dict[str, int]:
    with connection.cursor() as cursor:
        cursor.execute(
            r"""
            SELECT suburb::text, COUNT(*) AS house_sales
            FROM public.sale_detail
            WHERE property_type::text LIKE %s
              AND suburb IS NOT NULL
            GROUP BY suburb
            ORDER BY house_sales DESC, suburb
            """,
            property_type_parameters,
        )
        rows = [
            {"suburb": suburb, "house_sales": int(count)}
            for suburb, count in cursor.fetchall()
        ]

    st.subheader("House sales by suburb")
    st.caption(
        "Counts use property_type LIKE '%House%' and include all suburbs, "
        "independent of the sidebar filters and table row limit."
    )
    if rows:
        st.bar_chart(
            rows,
            x="suburb",
            y="house_sales",
            horizontal=False,
            sort=False,
            height=min(800, max(400, len(rows) * 24)),
            x_label="Suburb",
            y_label="House sales",
        )
    else:
        st.info("No House sales with a suburb were found.")

    return {row["suburb"]: row["house_sales"] for row in rows}
