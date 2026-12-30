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


# The column in public.sale_detail that holds the street address.
# Change this if your column has a different name.
_ADDRESS_COLUMN = "full_address"

_NOMINATIM_URL = os.environ.get(
    "NOMINATIM_SEARCH_URL",
    "https://nominatim.openstreetmap.org/search",
)
_REQUEST_INTERVAL_SECONDS = 1.1
_MAX_PROPERTIES_PER_MAP = 200
_LOOKUPS_PER_CLICK = 50
_GEOCODING_LOCK = threading.Lock()
_LAST_REQUEST_AT = 0.0

# OpenStreetMap gives individual addresses and buildings a rank of 30.
# Lower ranks are streets, suburbs and other larger areas.
_ADDRESS_PLACE_RANK = 30
_STREET_PLACE_RANK = 26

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
    """Show one map point for each property that matches the filters."""
    st.subheader("Property map")
    if not selected_suburbs:
        st.info("Select one or more suburbs to show their properties.")
        return

    columns = _fetch_column_names(connection)
    if _ADDRESS_COLUMN not in columns:
        st.error(
            f"Column `{_ADDRESS_COLUMN}` was not found in "
            "`public.sale_detail`. Set `_ADDRESS_COLUMN` in this file to one "
            f"of: {', '.join(f'`{name}`' for name in columns)}."
        )
        return

    properties, match_count = _fetch_properties(
        connection, selected_suburbs, selected_property_types
    )
    if not properties:
        st.info("No properties with an address match the selected filters.")
        return
    if match_count > len(properties):
        st.info(
            f"{match_count:,} properties match. The map covers the first "
            f"{len(properties)}, shared across the selected suburbs."
        )

    located = st.session_state.setdefault("property_map_locations", {})
    lookups = list(dict.fromkeys(row["lookup"] for row in properties))
    pending = [lookup for lookup in lookups if lookup not in located]

    if pending:
        batch = pending[:_LOOKUPS_PER_CLICK]
        st.caption(
            f"{len(pending)} of {len(lookups)} street addresses still need "
            "locating. Each new address takes about a second and is sent to "
            "the geocoding service."
        )
        if st.button(
            f"Locate {len(batch)} addresses", key="locate_properties"
        ):
            try:
                _locate(batch, located)
            except _GeocodingError as error:
                # Addresses located before the error are kept.
                st.session_state["property_map_error"] = str(error)
            st.rerun()

    error_message = st.session_state.pop("property_map_error", None)
    if error_message:
        st.error(f"Could not locate every address: {error_message}")

    points = _build_points(properties, located)
    if points:
        _render_points(points)
        st.caption(
            f"Showing {len(points)} of {len(properties)} properties. "
            "Blue points are at the address. Orange points are only on the "
            "right street, because the exact number was not found. "
            "Properties at the same spot, such as units in one building, "
            "are spread slightly apart."
        )

    not_found = [
        row["address"]
        for row in properties
        if row["lookup"] in located and located[row["lookup"]] is None
    ]
    if not_found:
        with st.expander(f"Addresses not found ({len(not_found)})"):
            st.dataframe(
                {"Address": not_found}, hide_index=True, width="stretch"
            )

    st.caption(
        "Geocoding: OpenStreetMap Nominatim. "
        "[Map data © OpenStreetMap contributors]"
        "(https://www.openstreetmap.org/copyright)."
    )


def _fetch_column_names(connection: psycopg.Connection) -> list[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'sale_detail'
            ORDER BY ordinal_position
            """
        )
        return [name for (name,) in cursor.fetchall()]


def _fetch_properties(
    connection: psycopg.Connection,
    selected_suburbs: list[str],
    selected_property_types: list[str],
) -> tuple[list[dict], int]:
    """Return one row per address sold, and how many addresses match."""
    address = sql.SQL("TRIM({}::text)").format(sql.Identifier(_ADDRESS_COLUMN))
    conditions = [
        sql.SQL("suburb::text = ANY(%s)"),
        sql.SQL("NULLIF({}, '') IS NOT NULL").format(address),
    ]
    parameters: list = [selected_suburbs]
    if selected_property_types:
        conditions.append(sql.SQL("property_type::text = ANY(%s)"))
        parameters.append(selected_property_types)
    parameters.append(_MAX_PROPERTIES_PER_MAP)

    query = sql.SQL(
        """
        SELECT
            MIN({address}) AS address,
            suburb::text AS suburb,
            COALESCE(
                STRING_AGG(DISTINCT property_type::text, ', '), 'Unknown'
            ) AS property_type,
            COUNT(*) AS sales_count,
            COUNT(*) OVER () AS match_count
        FROM public.sale_detail
        WHERE {conditions}
        GROUP BY LOWER({address}), suburb::text
        ORDER BY
            ROW_NUMBER() OVER (
                PARTITION BY suburb::text ORDER BY LOWER({address})
            ),
            suburb::text
        LIMIT %s
        """
    ).format(address=address, conditions=sql.SQL(" AND ").join(conditions))

    with connection.cursor() as cursor:
        cursor.execute(query, parameters)
        rows = cursor.fetchall()

    properties = [
        {
            "address": full_address,
            "suburb": suburb,
            "property_type": property_type,
            "sales_count": int(count),
            "lookup": _lookup_text(full_address, suburb),
        }
        for full_address, suburb, property_type, count, _ in rows
    ]
    return properties, rows[0][-1] if rows else 0


def _lookup_text(address: str, suburb: str) -> str:
    """Drop the unit number, and add the suburb if it is missing."""
    lookup = _UNIT_PREFIX.sub("", " ".join(address.split()))
    if suburb.casefold() not in lookup.casefold():
        lookup = f"{lookup}, {suburb}"
    if "australia" not in lookup.casefold():
        lookup = f"{lookup}, Australia"
    return lookup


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
        by_position[(latitude, longitude)].append(
            {
                "address": row["address"],
                "suburb": row["suburb"],
                "property_type": row["property_type"],
                "sales_count": row["sales_count"],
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


def _render_points(points: list[dict]) -> None:
    view = pdk.data_utils.compute_view(
        [[point["lon"], point["lat"]] for point in points]
    )
    view.zoom = min(view.zoom, 16)

    st.pydeck_chart(
        pdk.Deck(
            layers=[
                pdk.Layer(
                    "ScatterplotLayer",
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
                "text": "{address}\n{suburb}\n{property_type}\n"
                "Sales: {sales_count}\nLocation: {accuracy}"
            },
        ),
        height=500,
    )