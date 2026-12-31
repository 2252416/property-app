import hashlib
import math
import re
from collections import defaultdict

import psycopg
import pydeck as pdk
import streamlit as st
from psycopg import sql
from psycopg.rows import dict_row

from sales_by_suburb_chart import (
    DARK_THEME,
    LIGHT_THEME,
    UNKNOWN_TYPE,
)

_MAX_SALES_LOADED = 20_000

_POINTS_LAYER = "properties"
_FALLBACK_COLOR = [140, 140, 140, 210]

# Matches the unit in "5/12 Smith St", "Unit 5, 12 Smith St" and similar.
_UNIT_PREFIX = re.compile(
    r"^\s*(?:"
    r"(?:(?:unit|apartment|apt|flat|suite|shop|villa|townhouse)\s*)?"
    r"[a-z]{0,2}\d+[a-z]?\s*/\s*"
    r"|(?:unit|apartment|apt|flat|suite|shop|villa|townhouse)\s*"
    r"[a-z]{0,2}\d+[a-z]?\s*,?\s+"
    r")(?=\d)",
    re.IGNORECASE,
)


def render_property_map(
    connection: psycopg.Connection,
    where: sql.Composable,
    params: list,
) -> None:
    """Pin matching addresses in public.sale_detail, with full details.

    ``where``/``params`` come from sales_filters.build_where so the map
    always matches the KPIs, chart and detail table.
    """
    st.subheader("Sales Location Map")
    sales, sale_count = _fetch_sales(connection, where, params)
    properties = _group_by_address(sales)
    if not properties:
        st.info("No sales with an address match the selected filters.")
        return
    if sale_count > len(sales):
        st.warning(
            f"{sale_count:,} sales match, and the latest {len(sales):,} are "
            "loaded. Narrow the filters to see the rest."
        )

    points = _build_points(properties)
    selected = _render_points(points) if points else None
    st.caption(
        f"{len(points):,} of {len(properties):,} addresses are on the map. "
        "Click a point to see its full details. "
        "Addresses at the same spot, such as units in one building, are "
        "spread slightly apart."
    )

    chosen = next((row for row in properties if row["id"] == selected), None)
    if chosen:
        st.markdown("**Selected address**")
        st.text(chosen["address"])
        _render_table(chosen["sales"])

    no_coords = [
        row["address"]
        for row in properties
        if row["lat"] is None or row["lon"] is None
    ]
    if no_coords:
        with st.expander(f"Addresses without coordinates ({len(no_coords):,})"):
            st.dataframe(
                {"Address": no_coords}, hide_index=True, width="stretch"
            )
    with st.expander(f"Full details for all {len(sales):,} loaded sales"):
        _render_table(sales)


def _render_table(sales: list[dict]) -> None:
    number, day = st.column_config.NumberColumn, st.column_config.DateColumn
    st.dataframe(
        sales,
        hide_index=True,
        width="stretch",
        column_order=[
            "full_address",
            "contract_date",
            "purchase_price",
            *(
                name
                for name in sales[0]
                if name
                not in ("full_address", "contract_date", "purchase_price")
            ),
        ],
        column_config={
            **{name: name.replace("_", " ").capitalize() for name in sales[0]},
            "contract_date": day("Contract date", format="D MMM YYYY"),
            "settlement_date": day("Settlement date", format="D MMM YYYY"),
            "purchase_price": number("Purchase price", format="dollar"),
            "area_sqm": number("Area (sqm)", format="localized"),
            "property_id": number("Property ID", format="%d"),
        },
    )


def _fetch_sales(
    connection: psycopg.Connection,
    where: sql.Composable,
    params: list,
) -> tuple[list[dict], int]:
    """Return every column of the matching sales, and how many match."""
    conditions = [sql.SQL("NULLIF(TRIM(full_address), '') IS NOT NULL"), where]
    parameters: list = list(params)
    where = sql.SQL(" AND ").join(conditions)

    with connection.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            sql.SQL(
                "SELECT COUNT(*) AS sale_count FROM public.sale_detail WHERE {}"
            ).format(where),
            parameters,
        )
        sale_count = cursor.fetchone()["sale_count"]
        cursor.execute(
            sql.SQL(
                """
                SELECT
                    dealing_number, contract_date, settlement_date,
                    purchase_price, property_count, property_type,
                    property_id, property_name, unit_number, house_number,
                    street_name, suburb, postcode, area_sqm, zoning,
                    primary_purpose, strata_lot_number, highest_lot_seen,
                    legal_description, area, area_type, component_code,
                    source_file, full_address, lon_, lat_
                FROM public.sale_detail
                WHERE {}
                ORDER BY
                    contract_date DESC NULLS LAST,
                    full_address,
                    dealing_number
                LIMIT %s
                """
            ).format(where),
            [*parameters, _MAX_SALES_LOADED],
        )
        return cursor.fetchall(), sale_count


def _group_by_address(sales: list[dict]) -> list[dict]:
    """Return one entry per address, holding its sales, latest first."""
    properties: dict[tuple[str, str], dict] = {}
    for sale in sales:
        address, suburb = _clean(sale["full_address"]), _clean(sale["suburb"])
        key = (address.casefold(), suburb.casefold())
        if key not in properties:
            properties[key] = {
                "id": " | ".join(key),
                "address": address,
                "suburb": suburb,
                "lat": sale.get("lat_"),
                "lon": sale.get("lon_"),
                "sales": [],
            }
        else:
            # Fill in coordinates from another sale if the first was missing.
            entry = properties[key]
            if entry["lat"] is None and sale.get("lat_") is not None:
                entry["lat"] = sale["lat_"]
                entry["lon"] = sale["lon_"]
        properties[key]["sales"].append(sale)
    return list(properties.values())


def _clean(value: object) -> str:
    return "" if value is None else " ".join(str(value).split())


def _price_text(sale: dict) -> str:
    if sale["purchase_price"] is None:
        return "not recorded"
    price = f"${sale['purchase_price']:,.0f}"
    count = sale["property_count"] or 1
    return f"{price} for {count} properties" if count > 1 else price


def _color_for_type(property_type: str) -> list[int]:
    """Return an RGBA color matching the bar chart for this property type."""
    theme = DARK_THEME if st.context.theme.type == "dark" else LIGHT_THEME
    palette = theme["types"]

    if property_type == UNKNOWN_TYPE:
        return _hex_to_rgba(theme["neutral"][UNKNOWN_TYPE])

    slots = st.session_state.get("_property_type_color_slots", {})
    slot = slots.get(property_type)
    if slot is not None and slot < len(palette):
        return _hex_to_rgba(palette[slot])
    return _FALLBACK_COLOR


def _hex_to_rgba(hex_color: str, alpha: int = 210) -> list[int]:
    h = hex_color.lstrip("#")
    return [int(h[i:i + 2], 16) for i in (0, 2, 4)] + [alpha]


def _build_points(properties: list[dict]) -> list[dict]:
    by_position: dict[tuple[float, float], list[dict]] = defaultdict(list)
    for row in properties:
        if row["lat"] is None or row["lon"] is None:
            continue
        latitude, longitude = float(row["lat"]), float(row["lon"])
        latest = row["sales"][0]
        sold = latest["contract_date"]
        property_type = _clean(latest["property_type"]) or UNKNOWN_TYPE
        by_position[(latitude, longitude)].append(
            {
                "id": row["id"],
                "address": row["address"],
                "property_type": property_type,
                "price": _price_text(latest),
                "sold": f"{sold:%d %b %Y}" if sold else "not recorded",
                "sales_count": len(row["sales"]),
                "color": _color_for_type(property_type),
            }
        )

    points = []
    for (latitude, longitude), group in by_position.items():
        for index, point in enumerate(group):
            distance = 5 * math.sqrt(index)
            angle = index * 2.39996
            north = distance * math.cos(angle)
            east = distance * math.sin(angle)
            point["lat"] = latitude + north / 111_320
            point["lon"] = longitude + east / (
                111_320 * math.cos(math.radians(latitude))
            )
            points.append(point)
    return points


def _render_points(points: list[dict]) -> str | None:
    """Draw the map and return the id of the selected address."""
    view = pdk.data_utils.compute_view(
        [[point["lon"], point["lat"]] for point in points]
    )
    view.zoom = min(view.zoom, 16)

    # Highlight a point selected from the detail table.
    selected_address = st.session_state.get("selected_sale_address")
    highlight_points = []
    if selected_address:
        addr, suburb = selected_address
        target_id = f"{addr.casefold()} | {suburb.casefold()}"
        highlight_points = [p for p in points if p["id"] == target_id]
        if highlight_points:
            view = pdk.ViewState(
                latitude=highlight_points[0]["lat"],
                longitude=highlight_points[0]["lon"],
                zoom=15,
            )

    # Build a unique key from the point IDs so the chart re-renders when
    # the filtered data changes.
    fingerprint = hashlib.md5(
        ",".join(p["id"] for p in points).encode()
    ).hexdigest()[:8]

    layers = [
        pdk.Layer(
            "ScatterplotLayer",
            id=_POINTS_LAYER,
            data=points,
            get_position="[lon, lat]",
            get_fill_color="color",
            get_line_color=[255, 255, 255],
            get_radius=4,
            radius_min_pixels=6,
            radius_max_pixels=14,
            line_width_min_pixels=1,
            stroked=True,
            pickable=True,
        )
    ]
    if highlight_points:
        layers.append(
            pdk.Layer(
                "ScatterplotLayer",
                id="highlight",
                data=highlight_points,
                get_position="[lon, lat]",
                get_fill_color=[255, 215, 0, 255],
                get_line_color=[255, 69, 0],
                get_radius=10,
                radius_min_pixels=14,
                radius_max_pixels=28,
                line_width_min_pixels=3,
                stroked=True,
                pickable=True,
            )
        )

    event = st.pydeck_chart(
        pdk.Deck(
            layers=layers,
            initial_view_state=view,
            map_style=None,
            tooltip={
                "text": "{address}\n{property_type}\nLatest price: {price}\n"
                "Contract date: {sold}\nSales: {sales_count}"
            },
        ),
        height=500,
        on_select="rerun",
        selection_mode="single-object",
        key=f"property_map_{fingerprint}",
    )
    objects = event.selection.objects.get(_POINTS_LAYER, [])
    return objects[0]["id"] if objects else None
