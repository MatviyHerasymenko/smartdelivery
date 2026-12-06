"""Geospatial utilities: WGS 84 coordinate validation and Haversine distance."""

from __future__ import annotations

import math
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Union

from core.exceptions import ValidationFailed

CoordInput = Union[Decimal, int, float, str]

# Mean Earth radius in kilometers (per specification 02_DB_SCHEMA.md & 03_FSM_AND_FINANCE.md).
EARTH_RADIUS_KM = 6371.0
DISTANCE_QUANT = Decimal("0.01")
MIN_LAT = Decimal("-90")
MAX_LAT = Decimal("90")
MIN_LNG = Decimal("-180")
MAX_LNG = Decimal("180")


def _parse_coord(value: CoordInput, label: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValidationFailed(f"Некоректне значення координати ({label}).")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValidationFailed(f"Некоректне значення координати ({label}).") from exc
    if not dec.is_finite():
        raise ValidationFailed(f"Координата ({label}) має бути скінченним числом.")
    return dec


def validate_coordinates(lat: CoordInput, lng: CoordInput) -> tuple[Decimal, Decimal]:
    """Validate WGS 84 latitude [-90, 90] and longitude [-180, 180].

    Returns a pair of Decimal values or raises ValidationFailed.
    """
    lat_dec = _parse_coord(lat, "широта")
    lng_dec = _parse_coord(lng, "довгота")

    if lat_dec < MIN_LAT or lat_dec > MAX_LAT:
        raise ValidationFailed("Широта має бути в межах від -90 до 90 градусів.")
    if lng_dec < MIN_LNG or lng_dec > MAX_LNG:
        raise ValidationFailed("Довгота має бути в межах від -180 до 180 градусів.")
    return lat_dec, lng_dec


def haversine_km(
    lat1: CoordInput,
    lng1: CoordInput,
    lat2: CoordInput,
    lng2: CoordInput,
) -> Decimal:
    """Compute great-circle distance in km between two WGS 84 points.

    Uses the Haversine formula on a sphere with radius R = 6371 km:
        a = sin^2((phi2 - phi1) / 2) + cos(phi1) * cos(phi2) * sin^2((lam2 - lam1) / 2)
        d = 2 * R * arcsin(sqrt(a))

    The intermediate value ``a`` is clamped to [0.0, 1.0] to prevent domain
    errors in math.asin caused by IEEE 754 rounding on antipodal points.
    The result is rounded with ROUND_HALF_UP to 0.01 km as Decimal.
    """
    lat1_d, lng1_d = validate_coordinates(lat1, lng1)
    lat2_d, lng2_d = validate_coordinates(lat2, lng2)

    if lat1_d == lat2_d and lng1_d == lng2_d:
        return Decimal("0.00")

    phi1 = math.radians(float(lat1_d))
    phi2 = math.radians(float(lat2_d))
    d_phi = math.radians(float(lat2_d - lat1_d))
    d_lambda = math.radians(float(lng2_d - lng1_d))

    sin_dphi = math.sin(d_phi / 2.0)
    sin_dlambda = math.sin(d_lambda / 2.0)
    a = sin_dphi * sin_dphi + math.cos(phi1) * math.cos(phi2) * sin_dlambda * sin_dlambda
    a = min(1.0, max(0.0, a))

    distance = 2.0 * EARTH_RADIUS_KM * math.asin(math.sqrt(a))
    return Decimal(str(distance)).quantize(DISTANCE_QUANT, rounding=ROUND_HALF_UP)
