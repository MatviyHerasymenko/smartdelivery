"""Timezone helpers: UTC storage, Europe/Kyiv display & schedule evaluation."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from django.utils import timezone

KYIV_TZ = ZoneInfo("Europe/Kyiv")


def kyiv_now() -> datetime:
    """Return the current timezone-aware datetime converted to Europe/Kyiv."""
    return timezone.now().astimezone(KYIV_TZ)


def to_kyiv(dt: datetime) -> datetime:
    """Convert an aware datetime (e.g. UTC from DB) to Europe/Kyiv.

    Naive datetimes are rejected because all timestamps in SmartDelivery must
    be timezone-aware (USE_TZ=True).
    """
    if timezone.is_naive(dt):
        raise ValueError("Очікується datetime із часовою зоною (timezone-aware).")
    return dt.astimezone(KYIV_TZ)
