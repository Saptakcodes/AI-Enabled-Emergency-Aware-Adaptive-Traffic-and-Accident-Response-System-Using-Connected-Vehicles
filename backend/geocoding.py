# backend/geocoding.py
import os
import aiohttp
from fastapi import APIRouter, HTTPException
from typing import List, Dict, Any
from datetime import datetime, timedelta
from math import radians, sin, cos, sqrt, atan2

router = APIRouter(prefix="/geocode", tags=["geocoding"])

# ============= GEOAPIFY CONFIG =============
GEOAPIFY_API_KEY = os.getenv("GEOAPIFY_API_KEY")

# Cache reverse geocode results (1 hour TTL)
_cache = {}
_CACHE_TTL = timedelta(hours=1)


def _haversine_m(lat1, lon1, lat2, lon2):
    R = 6371000
    dlat = radians(lat2 - lat1)
    dlon = radians(lon2 - lon1)
    a = sin(dlat / 2) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(dlon / 2) ** 2
    c = 2 * atan2(sqrt(a), sqrt(1 - a))
    return R * c


# ============= REVERSE GEOCODE =============
@router.get("/reverse")
async def reverse_geocode(lat: float, lon: float) -> Dict[str, Any]:
    """
    Reverse geocode using Geoapify (standard GeoJSON response).
    Preserves the exact response shape expected by the frontend
    and by dev_routes.py.
    """
    if not GEOAPIFY_API_KEY:
        raise HTTPException(status_code=500, detail="Geoapify API key not configured")

    cache_key = f"{lat},{lon}"
    if cache_key in _cache:
        cached_result, cached_time = _cache[cache_key]
        if datetime.utcnow() - cached_time < _CACHE_TTL:
            return cached_result

    url = "https://api.geoapify.com/v1/geocode/reverse"
    params = {
        "lat": lat,
        "lon": lon,
        "limit": 1,
        "apiKey": GEOAPIFY_API_KEY,
        # Note: do NOT pass format=json; default GeoJSON returns "features"
    }

    default_empty = {
        "display_name": "No address found",
        "road": None,
        "city": None,
        "state": None,
        "country": None,
        "postcode": None,
        "neighbourhood": None,
        "suburb": None,
        "latitude": lat,
        "longitude": lon,
    }

    async with aiohttp.ClientSession() as session:
        try:
            async with session.get(url, params=params, timeout=10) as resp:
                if resp.status != 200:
                    text = await resp.text()
                    print(f"Geoapify reverse geocode error {resp.status}: {text}")
                    raise HTTPException(
                        status_code=resp.status,
                        detail="Geocoding service error",
                    )

                data = await resp.json()

                # Support standard GeoJSON ("features") and fallback ("results")
                features = data.get("features") or []
                if features:
                    item = features[0]
                    props = item.get("properties", {}) or {}
                    coords = (item.get("geometry") or {}).get("coordinates") or []
                    res_lon = coords[0] if len(coords) >= 2 else props.get("lon", lon)
                    res_lat = coords[1] if len(coords) >= 2 else props.get("lat", lat)
                else:
                    results = data.get("results") or []
                    if not results:
                        _cache[cache_key] = (default_empty, datetime.utcnow())
                        return default_empty
                    props = results[0] or {}
                    res_lat = props.get("lat", lat)
                    res_lon = props.get("lon", lon)

                display_name = (
                    props.get("formatted")
                    or props.get("address_line2")
                    or ", ".join(
                        filter(
                            None,
                            [
                                props.get("housenumber"),
                                props.get("street"),
                                props.get("city") or props.get("county"),
                                props.get("state"),
                                props.get("postcode"),
                                props.get("country"),
                            ],
                        )
                    )
                    or f"{lat}, {lon}"
                )

                formatted_result = {
                    "display_name": display_name,
                    "road": props.get("street"),
                    "city": props.get("city") or props.get("county"),
                    "state": props.get("state"),
                    "country": props.get("country"),
                    "postcode": props.get("postcode"),
                    "neighbourhood": (
                        props.get("suburb")
                        or props.get("district")
                        or props.get("neighbourhood")
                    ),
                    "suburb": props.get("suburb"),
                    "latitude": res_lat,
                    "longitude": res_lon,
                }

                _cache[cache_key] = (formatted_result, datetime.utcnow())
                return formatted_result

        except HTTPException:
            raise
        except Exception as e:
            print(f"Geoapify reverse geocode exception: {e}")
            return {
                **default_empty,
                "display_name": "Geocoding service unavailable",
            }


# ============= NEARBY PLACES =============
_CATEGORY_MAP = {
    "hospital": "healthcare.hospital",
    "police": "service.police",
    "fire_station": "service.fire_station",
    # allow direct Geoapify categories if passed
    "healthcare.hospital": "healthcare.hospital",
    "service.police": "service.police",
    "service.fire_station": "service.fire_station",
}


@router.get("/nearby-multi")
async def nearby_places_multi_geoapify(
    lat: float,
    lon: float,
    types: str = "hospital,police,fire_station",
    radius: int = 5000,
) -> Dict[str, List[Dict[str, Any]]]:
    """
    Find nearby places using Geoapify Places API.
    Preserves old response format: {type: [{name, lat, lon, distance, vicinity}]}
    and the 5km-step radius fallback up to 20km.
    """
    if not GEOAPIFY_API_KEY:
        raise HTTPException(status_code=500, detail="Geoapify API key not configured")

    type_list = [t.strip() for t in types.split(",")]
    results = {t: [] for t in type_list}

    MAX_RADIUS = 20000  # 20 km
    STEP = 5000         # 5 km

    url = "https://api.geoapify.com/v2/places"

    async with aiohttp.ClientSession() as session:
        for place_type in type_list:
            category = _CATEGORY_MAP.get(place_type)
            if not category:
                print(f"Unsupported place type for Geoapify: {place_type}")
                results[place_type] = []
                continue

            current_radius = radius
            found = False

            while not found and current_radius <= MAX_RADIUS:
                # Geoapify uses lon,lat order in circle/proximity
                params = {
                    "categories": category,
                    "filter": f"circle:{lon},{lat},{current_radius}",
                    "bias": f"proximity:{lon},{lat}",
                    "limit": 20,
                    "apiKey": GEOAPIFY_API_KEY,
                }

                try:
                    async with session.get(url, params=params, timeout=10) as resp:
                        if resp.status != 200:
                            text = await resp.text()
                            print(
                                f"Geoapify places error {resp.status} for {place_type}: {text}"
                            )
                            break

                        data = await resp.json()
                        features = data.get("features", [])

                        if not features:
                            current_radius += STEP
                            continue

                        filtered = []
                        for feat in features:
                            props = feat.get("properties", {})
                            geom = feat.get("geometry", {})
                            coords = geom.get("coordinates") or []

                            if len(coords) >= 2:
                                p_lon, p_lat = coords[0], coords[1]
                            else:
                                p_lat = props.get("lat")
                                p_lon = props.get("lon")

                            if p_lat is None or p_lon is None:
                                continue

                            distance = props.get("distance")
                            if distance is None:
                                distance = _haversine_m(lat, lon, p_lat, p_lon)

                            vicinity = (
                                props.get("address_line2")
                                or props.get("formatted")
                                or props.get("address_line1")
                                or ""
                            )

                            filtered.append(
                                {
                                    "name": props.get("name") or "Unnamed",
                                    "lat": p_lat,
                                    "lon": p_lon,
                                    "distance": distance,
                                    "vicinity": vicinity,
                                }
                            )

                        if filtered:
                            results[place_type] = sorted(
                                filtered, key=lambda x: x["distance"]
                            )
                            found = True
                        else:
                            current_radius += STEP

                except Exception as e:
                    print(f"Geoapify places request failed for {place_type}: {e}")
                    break

            if not found:
                results[place_type] = []

    return results