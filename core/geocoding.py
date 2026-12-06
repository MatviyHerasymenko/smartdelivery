"""OpenStreetMap Nominatim geocoding helpers with caching and graceful fallback.

Used strictly as a UX helper to suggest addresses from text and fill in a
human-readable Ukrainian street label when a user selects coordinates on a
Leaflet map. All delivery distance and fee calculations continue to use the
selected coordinates directly (`core.geo.haversine_km`), per TZ §4.1.3.1.
"""

from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal
from typing import Any

from django.core.cache import cache

from core.geo import validate_coordinates

NOMINATIM_REVERSE_URL = "https://nominatim.openstreetmap.org/reverse"
NOMINATIM_SEARCH_URL = "https://nominatim.openstreetmap.org/search"
NOMINATIM_USER_AGENT = "SmartDelivery/1.0 (https://github.com/smartdelivery; educational q-commerce app)"
REQUEST_TIMEOUT_SEC = 4.0
REVERSE_CACHE_TTL_SEC = 60 * 60 * 24  # 24 hours
SEARCH_CACHE_TTL_SEC = 60 * 60  # 1 hour


def _fetch_nominatim_json(url: str) -> Any:
    """Perform a GET request to Nominatim with required User-Agent and strict timeout."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": NOMINATIM_USER_AGENT,
            "Accept": "application/json",
            "Accept-Language": "uk,en;q=0.5",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SEC) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    return json.loads(raw)


def format_ukrainian_address(payload: dict[str, Any]) -> str:
    """Format a concise Ukrainian street address from a Nominatim JSON object."""
    addr = payload.get("address")
    if not isinstance(addr, dict):
        return str(payload.get("display_name") or "").strip()[:255]

    road = (
        addr.get("road")
        or addr.get("pedestrian")
        or addr.get("footway")
        or addr.get("residential")
        or addr.get("square")
        or ""
    ).strip()
    house_number = str(addr.get("house_number") or "").strip()
    city = (
        addr.get("city")
        or addr.get("town")
        or addr.get("village")
        or addr.get("municipality")
        or ""
    ).strip()
    suburb = (addr.get("suburb") or addr.get("borough") or "").strip()

    parts: list[str] = []
    if road and house_number:
        parts.append(f"{road}, {house_number}")
    elif road:
        parts.append(road)
    elif payload.get("name"):
        parts.append(str(payload["name"]).strip())

    if suburb and (not road or not city):
        parts.append(suburb)
    if city:
        parts.append(city)

    formatted = ", ".join(p for p in parts if p)
    if not formatted:
        formatted = str(payload.get("display_name") or "").strip()
    return formatted[:255]


def reverse_geocode(lat_raw: Any, lng_raw: Any) -> dict[str, Any]:
    """Resolve WGS 84 coordinates into a human-readable Ukrainian address."""
    lat, lng = validate_coordinates(lat_raw, lng_raw)
    # 5 decimal places (~1.1 m) gives high cache hit rate while preserving house-level precision.
    cache_key = f"sd_geo_rev_{lat:.5f}_{lng:.5f}"
    cached = cache.get(cache_key)
    if isinstance(cached, dict):
        return cached

    params = urllib.parse.urlencode(
        {
            "format": "jsonv2",
            "lat": f"{lat:.6f}",
            "lon": f"{lng:.6f}",
            "zoom": "18",
            "addressdetails": "1",
            "accept-language": "uk",
        }
    )
    try:
        data = _fetch_nominatim_json(f"{NOMINATIM_REVERSE_URL}?{params}")
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return {
            "lat": f"{lat:.6f}",
            "lng": f"{lng:.6f}",
            "address": "",
            "display_name": "",
            "found": False,
            "fallback": True,
        }

    if not isinstance(data, dict) or data.get("error"):
        result = {
            "lat": f"{lat:.6f}",
            "lng": f"{lng:.6f}",
            "address": "",
            "display_name": "",
            "found": False,
            "fallback": False,
        }
        cache.set(cache_key, result, REVERSE_CACHE_TTL_SEC)
        return result

    short_addr = format_ukrainian_address(data)
    result = {
        "lat": f"{lat:.6f}",
        "lng": f"{lng:.6f}",
        "address": short_addr,
        "display_name": str(data.get("display_name") or "")[:255],
        "found": bool(short_addr),
        "fallback": False,
    }
    cache.set(cache_key, result, REVERSE_CACHE_TTL_SEC)
    return result


def search_address(query: str, *, limit: int = 5) -> dict[str, Any]:
    """Search Ukrainian addresses via Nominatim and return normalized candidates."""
    cleaned = " ".join((query or "").strip().split())
    if len(cleaned) < 3:
        return {"results": [], "fallback": False}

    bounded_limit = max(1, min(int(limit), 7))
    query_digest = hashlib.sha256(cleaned.lower().encode("utf-8")).hexdigest()[:24]
    cache_key = f"sd_geo_src_{bounded_limit}_{query_digest}"
    cached = cache.get(cache_key)
    if isinstance(cached, dict):
        return cached

    params = urllib.parse.urlencode(
        {
            "format": "jsonv2",
            "q": cleaned[:160],
            "countrycodes": "ua",
            "limit": str(bounded_limit),
            "addressdetails": "1",
            "accept-language": "uk",
        }
    )
    try:
        data = _fetch_nominatim_json(f"{NOMINATIM_SEARCH_URL}?{params}")
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return {"results": [], "fallback": True}

    results: list[dict[str, str]] = []
    if isinstance(data, list):
        for item in data:
            if not isinstance(item, dict):
                continue
            try:
                lat, lng = validate_coordinates(
                    Decimal(str(item.get("lat"))),
                    Decimal(str(item.get("lon"))),
                )
            except Exception:
                continue
            short_addr = format_ukrainian_address(item)
            display_name = str(item.get("display_name") or short_addr).strip()[:255]
            if not short_addr:
                short_addr = display_name
            results.append(
                {
                    "address": short_addr,
                    "display_name": display_name,
                    "lat": f"{lat:.6f}",
                    "lng": f"{lng:.6f}",
                }
            )

    payload = {"results": results, "fallback": False}
    cache.set(cache_key, payload, SEARCH_CACHE_TTL_SEC)
    return payload
