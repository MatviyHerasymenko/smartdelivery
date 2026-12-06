"""Venue working-hours evaluation in Europe/Kyiv timezone (02_DB_SCHEMA.md §10.3).

Supports:
- regular daytime shifts (opens_at < closes_at, [opens_at, closes_at));
- overnight shifts crossing midnight (closes_at < opens_at, e.g., 18:00–02:00);
- week boundary transitions (Sunday overnight shift continuing into Monday morning);
- midnight closing (e.g., 10:00–00:00 where closes_at == 00:00);
- 24/7 mode (`all_day`);
- manual partner pause (`is_accepting_orders=False`) and inactive venues;
- DST transitions via ZoneInfo("Europe/Kyiv") local wall-clock time comparison.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, time

from django.utils import timezone

from catalog.models import Venue, Weekday, WorkingHours, WorkingHoursMode
from core.timeutils import to_kyiv

DEFAULT_OPENS_AT = time(9, 0)
DEFAULT_CLOSES_AT = time(21, 0)


def _index_working_hours(
    venue: Venue,
    hours_by_weekday: Mapping[int, WorkingHours] | None = None,
) -> Mapping[int, WorkingHours]:
    """Return a {weekday: WorkingHours} lookup without extra DB queries when prefetched."""
    if hours_by_weekday is not None:
        return hours_by_weekday
    return {row.weekday: row for row in venue.working_hours.all()}


def _is_overnight_shift(entry: WorkingHours) -> bool:
    """Return True if an `hours` entry wraps past midnight into the next day.

    Note: `opens_at == closes_at` is forbidden by the database CHECK constraint.
    A shift like 10:00–00:00 has `closes_at (00:00) < opens_at (10:00)`:
    it is open from 10:00 until 23:59:59.999999 of the same day, while its
    next-day tail `t < 00:00` is mathematically empty — matching "until midnight".
    """
    return (
        entry.mode == WorkingHoursMode.HOURS
        and entry.opens_at is not None
        and entry.closes_at is not None
        and entry.closes_at < entry.opens_at
    )


def is_open_at(
    venue: Venue,
    moment_utc: datetime | None = None,
    *,
    hours_by_weekday: Mapping[int, WorkingHours] | None = None,
) -> bool:
    """Determine whether `venue` is open for orders at `moment_utc` (Europe/Kyiv).

    Algorithm (02_DB_SCHEMA.md §10.3):
    1. Convert `moment_utc` to `Europe/Kyiv` wall-clock date/time (`d`, `t`).
    2. Immediately return False if venue is manually paused or deactivated.
    3. Inspect today's row `hours[d]` (a missing row is treated as `closed`):
       - `all_day` -> open;
       - regular shift (`opens_at < closes_at`): open iff `opens_at <= t < closes_at`;
       - overnight shift (`closes_at < opens_at`): open iff `t >= opens_at` (pre-midnight part).
    4. Inspect yesterday's row `hours[(d - 1) % 7]` (handles Sunday 6 -> Monday 0):
       - if yesterday had an overnight shift (`closes_at < opens_at`) and `t < closes_at` -> open
         (post-midnight tail, even if today itself is marked `closed`).
    5. Otherwise closed.
    """
    local_dt = to_kyiv(moment_utc if moment_utc is not None else timezone.now())
    if not venue.is_accepting_orders or not venue.is_active:
        return False

    hours = _index_working_hours(venue, hours_by_weekday)
    weekday = local_dt.weekday()
    # Compare naive wall-clock time against WorkingHours TimeField values.
    # Because local_dt is already converted via ZoneInfo("Europe/Kyiv"),
    # DST transitions are handled automatically without manual offset arithmetic.
    current_time = local_dt.time()

    today = hours.get(weekday)
    if today is not None:
        if today.mode == WorkingHoursMode.ALL_DAY:
            return True
        if (
            today.mode == WorkingHoursMode.HOURS
            and today.opens_at is not None
            and today.closes_at is not None
        ):
            if today.opens_at < today.closes_at:
                # Regular shift: opens_at inclusive, closes_at exclusive.
                if today.opens_at <= current_time < today.closes_at:
                    return True
            else:
                # Overnight shift: open from opens_at up to midnight.
                if current_time >= today.opens_at:
                    return True

    # Post-midnight tail of yesterday's overnight shift (Sunday=6 wraps cleanly to Monday=0).
    yesterday = hours.get((weekday - 1) % 7)
    if (
        yesterday is not None
        and _is_overnight_shift(yesterday)
        and yesterday.closes_at is not None
        and current_time < yesterday.closes_at
    ):
        return True

    return False


def format_working_hours_row(entry: WorkingHours | None) -> str:
    """Format a single WorkingHours row as concise Ukrainian text."""
    if entry is None or entry.mode == WorkingHoursMode.CLOSED:
        return "Вихідний"
    if entry.mode == WorkingHoursMode.ALL_DAY:
        return "Цілодобово"
    if entry.opens_at is not None and entry.closes_at is not None:
        return f"{entry.opens_at.strftime('%H:%M')}–{entry.closes_at.strftime('%H:%M')}"
    return "Вихідний"


def get_today_schedule_display(
    venue: Venue,
    moment_utc: datetime | None = None,
    *,
    hours_by_weekday: Mapping[int, WorkingHours] | None = None,
) -> str:
    """Return a human-readable Ukrainian description of today's schedule in Europe/Kyiv."""
    local_dt = to_kyiv(moment_utc if moment_utc is not None else timezone.now())
    hours = _index_working_hours(venue, hours_by_weekday)
    weekday = local_dt.weekday()
    current_time = local_dt.time()

    today = hours.get(weekday)
    base_label = format_working_hours_row(today)

    # If today is closed, but we are currently inside yesterday's overnight shift tail,
    # surface that clearly to the user.
    if (today is None or today.mode == WorkingHoursMode.CLOSED):
        yesterday = hours.get((weekday - 1) % 7)
        if (
            yesterday is not None
            and _is_overnight_shift(yesterday)
            and yesterday.closes_at is not None
            and current_time < yesterday.closes_at
        ):
            base_label = f"До {yesterday.closes_at.strftime('%H:%M')} (нічна зміна)"

    if not venue.is_accepting_orders:
        return f"{base_label} (тимчасово призупинено)"
    return base_label


def create_default_working_hours(venue: Venue) -> list[WorkingHours]:
    """Create 7 default WorkingHours rows (Mon–Sun, 09:00–21:00) for a new venue."""
    rows = [
        WorkingHours(
            venue=venue,
            weekday=weekday,
            mode=WorkingHoursMode.HOURS,
            opens_at=DEFAULT_OPENS_AT,
            closes_at=DEFAULT_CLOSES_AT,
        )
        for weekday in Weekday.values
    ]
    return WorkingHours.objects.bulk_create(rows)
