import json
import math
import os
import re
import threading
import time
from collections import defaultdict
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import psycopg
import pydeck as pdk
import streamlit as st
from psycopg import sql
from psycopg.rows import dict_row


_NOMINATIM_URL = os.environ.get(
    "NOMINATIM_SEARCH_URL",
    "https://nominatim.openstreetmap.org/search",
)
_REQUEST_INTERVAL_SECONDS = 1.1
_MAX_SALES_LOADED = 20_000
_LOOKUPS_PER_CLICK = 5000
_GEOCODING_LOCK = threading.Lock()
_LAST_REQUEST_AT = 0.0

# OpenStreetMap gives individual addresses and buildings a rank of 30.
# Lower ranks are streets, suburbs and other larger areas.
_ADDRESS_PLACE_RANK = 30
_STREET_PLACE_RANK = 26

_POINTS_LAYER = "properties"
_EXACT_COLOR = [37, 125, 224, 210]
_STREET_COLOR = [244, 114, 48, 210]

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


class _GeocodingError(Exception):
    pass


@st.cache_data(ttl=30 * 24 * 60 * 60, show_spinner=False)
def _geocode_address(
    lookup: str, search_url: str
) -> tuple[float, float, int] | None:
    """Return latitude, longitude and place rank, or None if not found."""
    global _LAST_REQUEST_AT

    query = urlencode(
        {
            "q": lookup,
            "format": "jsonv2",
            "limit": 1,
            "countrycodes": "au",
        }
    )

    with _GEOCODING_LOCK:
        delay = _REQUEST_INTERVAL_SECONDS - (
            time.monotonic() - _LAST_REQUEST_AT
        )
        if delay > 0:
            time.sleep(delay)

        try:
            request = Request(
                f"{search_url}?{query}",
                headers={
                    "User-Agent": "blank-app-property-sales-dashboard/1.0"
                },
            )
            with urlopen(request, timeout=10) as response:
                results = json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            raise _GeocodingError(
                f"OpenStreetMap lookup failed (HTTP {error.code})."
            ) from error
        except (TimeoutError, URLError, OSError) as error:
            raise _GeocodingError(
                f"OpenStreetMap lookup failed ({type(error).__name__})."
            ) from error
        # These two are kinds of ValueError, so they must be checked first.
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise _GeocodingError(
                "OpenStreetMap returned an invalid response."
            ) from error
        except ValueError as error:
            raise _GeocodingError(
                "The configured geocoding service URL is invalid."
            ) from error
        finally:
            _LAST_REQUEST_AT = time.monotonic()

    if not results:
        return None

    try:
        result = results[0]
        latitude, longitude = float(result["lat"]), float(result["lon"])
        place_rank = int(result["place_rank"])
    except (IndexError, KeyError, TypeError, ValueError) as error:
        raise _GeocodingError(
            "OpenStreetMap returned invalid coordinates."
        ) from error

    # A suburb or postcode match would put the point in the wrong place.
    if place_rank < _STREET_PLACE_RANK:
        return None
    return latitude, longitude, place_rank


def render_property_map(
    connection: psycopg.Connection,
    selected_suburbs: list[str],
    selected_property_types: list[str],
) -> None:
    """Pin every address in public.sale_detail and show its full details.

    An empty filter includes everything.
    """
    st.subheader("Property map")
    sales, sale_count = _fetch_sales(
        connection, selected_suburbs, selected_property_types
    )
    properties = _group_by_address(sales)
    if not properties:
        st.info("No sales with an address match the selected filters.")
        return
    if sale_count > len(sales):
        st.warning(
            f"{sale_count:,} sales match, and the latest {len(sales):,} are "
            "loaded. Filter by suburb or property type to see the rest."
        )

    located = st.session_state.setdefault("property_map_locations", {})
    lookups = list(dict.fromkeys(row["lookup"] for row in properties))
    pending = [lookup for lookup in lookups if lookup not in located]
    if pending:
        _render_locate_button(pending, located)

    error_message = st.session_state.pop("property_map_error", None)
    if error_message:
        st.error(f"Could not locate every address: {error_message}")

    points = _build_points(properties, located)
    selected = _render_points(points) if points else None
    st.caption(
        f"{len(points):,} of {len(properties):,} addresses are on the map. "
        "Click a point to see its full details. Orange points are only on "
        "the right street, because the exact number was not found. "
        "Addresses at the same spot, such as units in one building, are "
        "spread slightly apart."
    )

    chosen = next((row for row in properties if row["id"] == selected), None)
    if chosen:
        st.markdown("**Selected address**")
        st.text(chosen["address"])
        _render_table(chosen["sales"])

    not_found = [
        row["address"]
        for row in properties
        if row["lookup"] in located and located[row["lookup"]] is None
    ]
    if not_found:
        with st.expander(f"Addresses not found ({len(not_found):,})"):
            st.dataframe(
                {"Address": not_found}, hide_index=True, width="stretch"
            )
    with st.expander(f"Full details for all {len(sales):,} loaded sales"):
        _render_table(sales)

    st.caption(
        "Geocoding: OpenStreetMap Nominatim. "
        "[Map data © OpenStreetMap contributors]"
        "(https://www.openstreetmap.org/copyright)."
    )


def _render_locate_button(pending: list[str], located: dict) -> None:
    batch = pending[:_LOOKUPS_PER_CLICK]
    st.caption(
        f"Street addresses still to locate: {len(pending):,}. Each new "
        "address takes about a second and is sent to the geocoding service."
    )
    if st.button(
        f"Locate next addresses ({len(batch)})", key="locate_properties"
    ):
        try:
            _locate(batch, located)
        except _GeocodingError as error:
            # Addresses located before the error are kept.
            st.session_state["property_map_error"] = str(error)
        st.rerun()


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
    selected_suburbs: list[str],
    selected_property_types: list[str],
) -> tuple[list[dict], int]:
    """Return every column of the matching sales, and how many match."""
    conditions = [sql.SQL("NULLIF(TRIM(full_address), '') IS NOT NULL")]
    parameters: list = []
    if selected_suburbs:
        conditions.append(sql.SQL("suburb = ANY(%s)"))
        parameters.append(selected_suburbs)
    if selected_property_types:
        conditions.append(sql.SQL("property_type = ANY(%s)"))
        parameters.append(selected_property_types)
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
                    source_file, full_address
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
                "lookup": _lookup_text(sale),
                "sales": [],
            }
        properties[key]["sales"].append(sale)
    return list(properties.values())


def _clean(value: object) -> str:
    return "" if value is None else " ".join(str(value).split())


def _lookup_text(sale: dict) -> str:
    """Return the address to search for, without any unit number."""
    house, street = _clean(sale["house_number"]), _clean(sale["street_name"])
    suburb, postcode = _clean(sale["suburb"]), _clean(sale["postcode"])
    if house and street:
        lookup = (
            f"{house} {street}, {suburb}" if suburb else f"{house} {street}"
        )
    else:
        lookup = _UNIT_PREFIX.sub("", _clean(sale["full_address"]))
        if suburb.casefold() not in lookup.casefold():
            lookup = f"{lookup}, {suburb}"
    if postcode and postcode not in lookup.split():
        lookup = f"{lookup} {postcode}"
    return f"{lookup}, Australia"


def _price_text(sale: dict) -> str:
    if sale["purchase_price"] is None:
        return "not recorded"
    price = f"${sale['purchase_price']:,.0f}"
    # One price can cover several properties sold together.
    count = sale["property_count"] or 1
    return f"{price} for {count} properties" if count > 1 else price


def _locate(lookups: list[str], located: dict) -> None:
    progress = st.progress(0.0, text="Locating addresses…")
    for index, lookup in enumerate(lookups, start=1):
        located[lookup] = _geocode_address(lookup, _NOMINATIM_URL)
        progress.progress(
            index / len(lookups),
            text=f"Located {index} of {len(lookups)} addresses",
        )
    progress.empty()


def _build_points(properties: list[dict], located: dict) -> list[dict]:
    by_position: dict[tuple[float, float], list[dict]] = defaultdict(list)
    for row in properties:
        location = located.get(row["lookup"])
        if location is None:
            continue
        latitude, longitude, place_rank = location
        is_exact = place_rank >= _ADDRESS_PLACE_RANK
        latest = row["sales"][0]
        sold = latest["contract_date"]
        by_position[(latitude, longitude)].append(
            {
                "id": row["id"],
                "address": row["address"],
                "property_type": _clean(latest["property_type"]) or "Unknown",
                "price": _price_text(latest),
                "sold": f"{sold:%d %b %Y}" if sold else "not recorded",
                "sales_count": len(row["sales"]),
                "accuracy": "Address" if is_exact else "Street only",
                "color": _EXACT_COLOR if is_exact else _STREET_COLOR,
            }
        )

    points = []
    for (latitude, longitude), group in by_position.items():
        for index, point in enumerate(group):
            # A small spiral keeps every property visible at a shared spot.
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

    event = st.pydeck_chart(
        pdk.Deck(
            layers=[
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
            ],
            initial_view_state=view,
            map_style=None,
            tooltip={
                "text": "{address}\n{property_type}\nLatest price: {price}\n"
                "Contract date: {sold}\nSales: {sales_count}\n"
                "Location: {accuracy}"
            },
        ),
        height=500,
        on_select="rerun",
        selection_mode="single-object",
        key="property_map",
    )
    objects = event.selection.objects.get(_POINTS_LAYER, [])
    return objects[0]["id"] if objects else None