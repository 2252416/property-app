import altair as alt
import psycopg
import streamlit as st
from psycopg import sql

DEFAULT_SUBURBS_SHOWN = 15
MAX_SUBURBS_SHOWN = 500
MAX_PROPERTY_TYPES = 6  # Smaller types beyond this are grouped together.
OTHER_TYPES = "Other types"
UNKNOWN_TYPE = "Unknown"

# Colorblind-friendly colors, chosen separately for each theme.
LIGHT_THEME = {
    "types": ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17"],
    "neutral": {UNKNOWN_TYPE: "#8c8c8c", OTHER_TYPES: "#bdbdbd"},
    "text": "#191919",
    "grid": "#e7e7e7",
    "background": "#ffffff",
}
DARK_THEME = {
    "types": ["#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23"],
    "neutral": {UNKNOWN_TYPE: "#8c8c8c", OTHER_TYPES: "#5f5f5f"},
    "text": "#efefef",
    "grid": "#303030",
    "background": "#0e1117",
}


def render_sales_by_suburb_chart(
    connection: psycopg.Connection,
    selected_suburbs: list[str],
    selected_property_types: list[str],
) -> dict[str, int]:
    """Render the chart and return total sales for every matching suburb."""
    rows = _fetch_sales(connection, selected_suburbs, selected_property_types)

    # Rows arrive ordered by suburb total, so this dict is largest first.
    sales_by_suburb: dict[str, int] = {}
    for row in rows:
        suburb = row["suburb"]
        sales_by_suburb[suburb] = (
            sales_by_suburb.get(suburb, 0) + row["sales_count"]
        )

    st.subheader("Sales by suburb and property type")
    if not rows:
        st.info("No sales match the selected filters.")
        return sales_by_suburb

    suburb_count = len(sales_by_suburb)
    shown_count = suburb_count
    if suburb_count > DEFAULT_SUBURBS_SHOWN:
        shown_count = st.slider(
            "Number of suburbs to show",
            min_value=5,
            max_value=min(MAX_SUBURBS_SHOWN, suburb_count),
            value=DEFAULT_SUBURBS_SHOWN,
            key="sales_by_suburb_shown_count",
        )

    top_suburbs = list(sales_by_suburb)[:shown_count]
    if shown_count < suburb_count:
        shown_sales = sum(sales_by_suburb[suburb] for suburb in top_suburbs)
        share = shown_sales / sum(sales_by_suburb.values())
        st.caption(
            f"Top {shown_count} of {suburb_count:,} suburbs, "
            f"covering {share:.0%} of matching sales."
        )

    st.altair_chart(
        _build_chart(rows, top_suburbs, sales_by_suburb),
        width="stretch",
    )

    with st.expander(f"View data for all {suburb_count:,} suburbs"):
        st.dataframe(
            rows,
            hide_index=True,
            width="stretch",
            column_config={
                "suburb": "Suburb",
                "property_type": "Property type",
                "sales_count": st.column_config.NumberColumn(
                    "Sales", format="localized"
                ),
            },
        )

    return sales_by_suburb


def _fetch_sales(
    connection: psycopg.Connection,
    selected_suburbs: list[str],
    selected_property_types: list[str],
) -> list[dict[str, str | int]]:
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
        WITH sales_by_type AS (
            SELECT
                suburb::text AS suburb,
                COALESCE(property_type::text, 'Unknown') AS property_type,
                COUNT(*) AS sales_count
            FROM public.sale_detail
            WHERE {}
            GROUP BY
                suburb,
                COALESCE(property_type::text, 'Unknown')
        )
        SELECT suburb, property_type, sales_count
        FROM sales_by_type
        ORDER BY
            SUM(sales_count) OVER (PARTITION BY suburb) DESC,
            suburb,
            property_type
        """
    ).format(sql.SQL(" AND ").join(conditions))

    with connection.cursor() as cursor:
        cursor.execute(query, parameters)
        return [
            {
                "suburb": suburb,
                "property_type": property_type,
                "sales_count": int(count),
            }
            for suburb, property_type, count in cursor.fetchall()
        ]


def _assign_colors(property_types: list[str], palette: list[str]) -> list[str]:
    """Keep each type's color the same when the filters change."""
    slots = st.session_state.setdefault("_property_type_color_slots", {})
    taken: set[int] = set()
    for property_type in property_types:
        slot = slots.get(property_type)
        if slot is None or slot in taken:
            free = [i for i in range(len(palette)) if i not in taken]
            unused = [i for i in free if i not in slots.values()]
            slot = (unused or free)[0]
            slots[property_type] = slot
        taken.add(slot)
    return [palette[slots[property_type]] for property_type in property_types]


def _build_chart(
    rows: list[dict[str, str | int]],
    top_suburbs: list[str],
    sales_by_suburb: dict[str, int],
) -> alt.LayerChart:
    theme = DARK_THEME if st.context.theme.type == "dark" else LIGHT_THEME

    # Rank types on all matching sales, so moving the slider changes nothing.
    type_totals: dict[str, int] = {}
    for row in rows:
        if row["property_type"] != UNKNOWN_TYPE:
            type_totals[row["property_type"]] = (
                type_totals.get(row["property_type"], 0) + row["sales_count"]
            )
    main_types = sorted(type_totals, key=lambda t: (-type_totals[t], t))[
        :MAX_PROPERTY_TYPES
    ]

    visible = set(top_suburbs)
    counts: dict[tuple[str, str], int] = {}
    for row in rows:
        if row["suburb"] not in visible:
            continue
        property_type = row["property_type"]
        if property_type not in main_types and property_type != UNKNOWN_TYPE:
            property_type = OTHER_TYPES
        key = (row["suburb"], property_type)
        counts[key] = counts.get(key, 0) + row["sales_count"]

    present = {property_type for _, property_type in counts}
    neutral_types = [t for t in (OTHER_TYPES, UNKNOWN_TYPE) if t in present]
    type_order = main_types + neutral_types
    colors = _assign_colors(main_types, theme["types"]) + [
        theme["neutral"][t] for t in neutral_types
    ]

    segments = [
        {
            "suburb": suburb,
            "property_type": property_type,
            "sales_count": count,
            "suburb_total": sales_by_suburb[suburb],
            "share": count / sales_by_suburb[suburb],
            "type_order": type_order.index(property_type),
        }
        for (suburb, property_type), count in counts.items()
    ]
    totals = [
        {"suburb": suburb, "suburb_total": sales_by_suburb[suburb]}
        for suburb in top_suburbs
    ]

    y = alt.Y(
        "suburb:N",
        sort=top_suburbs,
        title=None,
        scale=alt.Scale(paddingInner=0.3, paddingOuter=0.15),
        axis=alt.Axis(
            labelFontSize=13,
            labelColor=theme["text"],
            labelLimit=220,
            labelOverlap=False,
            labelPadding=8,
            ticks=False,
            domain=False,
        ),
    )

    bars = (
        alt.Chart(alt.Data(values=segments))
        .mark_bar(stroke=theme["background"], strokeWidth=1)
        .encode(
            x=alt.X(
                "sales_count:Q",
                title="Number of sales",
                stack="zero",
                axis=alt.Axis(
                    format=",d",
                    tickMinStep=1,
                    tickCount=5,
                    gridColor=theme["grid"],
                ),
            ),
            y=y,
            color=alt.Color(
                "property_type:N",
                title=None,
                scale=alt.Scale(domain=type_order, range=colors),
                legend=alt.Legend(
                    orient="top",
                    direction="horizontal",
                    columns=4,
                    labelFontSize=13,
                    labelLimit=200,
                    symbolType="square",
                    symbolStrokeWidth=0,
                ),
            ),
            order=alt.Order("type_order:Q"),
            tooltip=[
                alt.Tooltip("suburb:N", title="Suburb"),
                alt.Tooltip("property_type:N", title="Property type"),
                alt.Tooltip("sales_count:Q", title="Sales", format=",d"),
                alt.Tooltip("share:Q", title="Share of suburb", format=".0%"),
                alt.Tooltip("suburb_total:Q", title="Suburb total", format=",d"),
            ],
        )
    )
    total_labels = (
        alt.Chart(alt.Data(values=totals))
        .mark_text(align="left", dx=6, fontSize=13, color=theme["text"])
        .encode(
            x=alt.X("suburb_total:Q"),
            y=y,
            text=alt.Text("suburb_total:Q", format=",d"),
        )
    )

    # A fixed height per suburb means labels never overlap.
    return (bars + total_labels).properties(height=alt.Step(28))