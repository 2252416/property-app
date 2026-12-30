import json
import os
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import streamlit as st


_NOMINATIM_URL = os.environ.get(
    "NOMINATIM_SEARCH_URL",
    "https://nominatim.openstreetmap.org/search",
)
_REQUEST_INTERVAL_SECONDS = 1.1
_MAX_SUBURBS_PER_MAP = 10
_GEOCODING_LOCK = threading.Lock()
_LAST_REQUEST_AT = 0.0


class _GeocodingError(Exception):
    pass


@st.cache_data(ttl=30 * 24 * 60 * 60, show_spinner=False)
def _geocode_suburb(
    suburb: str, search_url: str
) -> tuple[float, float] | None:
    global _LAST_REQUEST_AT

    query = urlencode(
        {
            "q": f"{suburb}, Australia",
            "format": "jsonv2",
            "limit": 1,
            "countrycodes": "au",
        }
    )
    request = Request(
        f"{search_url}?{query}",
        headers={"User-Agent": "blank-app-property-sales-dashboard/1.0"},
    )

    with _GEOCODING_LOCK:
        delay = _REQUEST_INTERVAL_SECONDS - (
            time.monotonic() - _LAST_REQUEST_AT
        )
        if delay > 0:
            time.sleep(delay)
        _LAST_REQUEST_AT = time.monotonic()

        try:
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
        except ValueError as error:
            raise _GeocodingError(
                "The configured geocoding service URL is invalid."
            ) from error
        except json.JSONDecodeError as error:
            raise _GeocodingError(
                "OpenStreetMap returned an invalid response."
            ) from error

    if not results:
        return None

    try:
        return float(results[0]["lat"]), float(results[0]["lon"])
    except (IndexError, KeyError, TypeError, ValueError) as error:
        raise _GeocodingError(
            "OpenStreetMap returned invalid suburb coordinates."
        ) from error


def render_suburb_map(
    suburbs: list[str], house_sales_by_suburb: dict[str, int]
) -> None:
    st.subheader("Approximate suburb map")
    unique_suburbs = tuple(sorted(set(suburbs)))

    if not unique_suburbs:
        st.info("Select one or more suburbs to show approximate map points.")
        return
    if len(unique_suburbs) > _MAX_SUBURBS_PER_MAP:
        st.info(
            f"Select {_MAX_SUBURBS_PER_MAP} or fewer suburbs to show the map."
        )
        return

    if st.button("Locate selected suburbs", key="locate_selected_suburbs"):
        points = []
        not_found = []
        try:
            for suburb in unique_suburbs:
                coordinates = _geocode_suburb(suburb, _NOMINATIM_URL)
                if coordinates is None:
                    not_found.append(suburb)
                else:
                    latitude, longitude = coordinates
                    points.append({
                        "lat": latitude,
                        "lon": longitude,
                        "suburb": suburb,
                        "house_sales": house_sales_by_suburb.get(suburb, 0),
                    })
        except _GeocodingError as error:
            st.error(f"Could not load the suburb map: {error}")
            return

        st.session_state["suburb_map_result"] = {
            "suburbs": unique_suburbs,
            "points": points,
            "not_found": not_found,
        }

    result = st.session_state.get("suburb_map_result")
    if not result or result["suburbs"] != unique_suburbs:
        st.caption("Click “Locate selected suburbs” to load the map.")
        return

    if result["points"]:
        map_points = [
            {
                **point,
                "house_sales": house_sales_by_suburb.get(point["suburb"], 0),
            }
            for point in result["points"]
        ]
        st.map(
            map_points,
            latitude="lat",
            longitude="lon",
            size="house_sales",
            height=500,
            alt="Approximate suburb locations sized by House sales count",
        )
    if result["not_found"]:
        st.warning(
            "No map location was found for: "
            + ", ".join(result["not_found"])
        )
    st.caption(
        "Markers show approximate suburb locations, not individual properties; "
        "larger markers indicate more House sales. "
        "Only selected suburb names are looked up; full addresses are not sent. "
        "Geocoding: OpenStreetMap Nominatim. "
        "[Map data © OpenStreetMap contributors]"
        "(https://www.openstreetmap.org/copyright)."
    )
