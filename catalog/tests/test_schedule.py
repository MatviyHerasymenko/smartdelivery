"""Working-hours evaluation tests including overnight shifts, 24/7, pause, and Kyiv DST (Stage 2)."""

from __future__ import annotations

from datetime import datetime, time, timezone as dt_timezone
from decimal import Decimal

from django.test import TestCase

from accounts.services import register_partner
from catalog.models import Venue, VenueCategory, Weekday, WorkingHours, WorkingHoursMode
from catalog.schedule import (
    create_default_working_hours,
    get_today_schedule_display,
    is_open_at,
)
from core.timeutils import KYIV_TZ


def _kyiv_as_utc(year: int, month: int, day: int, hour: int, minute: int, fold: int = 0) -> datetime:
    """Build an aware Europe/Kyiv datetime and convert it to UTC for schedule checks."""
    local_dt = datetime(year, month, day, hour, minute, tzinfo=KYIV_TZ, fold=fold)
    return local_dt.astimezone(dt_timezone.utc)


class ScheduleEvaluationTests(TestCase):
    def setUp(self):
        self.category = VenueCategory.objects.create(
            name="Ресторани",
            slug="restaurants",
        )
        self.partner = register_partner(
            email="sched.partner@example.com",
            password="StrongPassword123!",
            full_name="Партнер Графік",
        )
        self.venue = Venue.objects.create(
            owner=self.partner,
            category=self.category,
            name="Нічна Кухня",
            phone="+380501234567",
            address_text="м. Київ",
            latitude=Decimal("50.450100"),
            longitude=Decimal("30.523400"),
            is_active=True,
            is_accepting_orders=True,
        )

    def _set_day(
        self,
        weekday: int,
        mode: str,
        opens_at: time | None = None,
        closes_at: time | None = None,
    ) -> WorkingHours:
        row, _ = WorkingHours.objects.update_or_create(
            venue=self.venue,
            weekday=weekday,
            defaults={
                "mode": mode,
                "opens_at": opens_at,
                "closes_at": closes_at,
            },
        )
        return row

    def test_regular_shift_inclusive_open_exclusive_close(self):
        # 2026-06-01 is Monday
        self._set_day(Weekday.MONDAY, WorkingHoursMode.HOURS, time(9, 0), time(21, 0))

        self.assertFalse(is_open_at(self.venue, _kyiv_as_utc(2026, 6, 1, 8, 59)))
        self.assertTrue(is_open_at(self.venue, _kyiv_as_utc(2026, 6, 1, 9, 0)))
        self.assertTrue(is_open_at(self.venue, _kyiv_as_utc(2026, 6, 1, 20, 59)))
        self.assertFalse(is_open_at(self.venue, _kyiv_as_utc(2026, 6, 1, 21, 0)))

    def test_overnight_shift_monday_into_closed_tuesday(self):
        # Mon 18:00–02:00, Tue closed
        self._set_day(Weekday.MONDAY, WorkingHoursMode.HOURS, time(18, 0), time(2, 0))
        self._set_day(Weekday.TUESDAY, WorkingHoursMode.CLOSED)

        # Mon 2026-06-01 17:59 -> closed; 18:00 & 23:30 -> open
        self.assertFalse(is_open_at(self.venue, _kyiv_as_utc(2026, 6, 1, 17, 59)))
        self.assertTrue(is_open_at(self.venue, _kyiv_as_utc(2026, 6, 1, 18, 0)))
        self.assertTrue(is_open_at(self.venue, _kyiv_as_utc(2026, 6, 1, 23, 30)))

        # Tue 2026-06-02 01:30 -> open (tail of Monday's overnight shift)
        self.assertTrue(is_open_at(self.venue, _kyiv_as_utc(2026, 6, 2, 1, 30)))
        self.assertIn("02:00", get_today_schedule_display(self.venue, _kyiv_as_utc(2026, 6, 2, 1, 30)))

        # Tue 02:00 -> closed (exclusive boundary)
        self.assertFalse(is_open_at(self.venue, _kyiv_as_utc(2026, 6, 2, 2, 0)))
        self.assertEqual(
            get_today_schedule_display(self.venue, _kyiv_as_utc(2026, 6, 2, 12, 0)),
            "Вихідний",
        )

    def test_week_boundary_sunday_overnight_into_monday(self):
        # Sun (6) 20:00–03:00, Mon (0) closed
        self._set_day(Weekday.SUNDAY, WorkingHoursMode.HOURS, time(20, 0), time(3, 0))
        self._set_day(Weekday.MONDAY, WorkingHoursMode.CLOSED)

        # 2026-05-31 is Sunday, 2026-06-01 is Monday
        self.assertTrue(is_open_at(self.venue, _kyiv_as_utc(2026, 5, 31, 22, 0)))
        self.assertTrue(is_open_at(self.venue, _kyiv_as_utc(2026, 6, 1, 2, 59)))
        self.assertFalse(is_open_at(self.venue, _kyiv_as_utc(2026, 6, 1, 3, 0)))

    def test_all_day_mode(self):
        self._set_day(Weekday.MONDAY, WorkingHoursMode.ALL_DAY)

        self.assertTrue(is_open_at(self.venue, _kyiv_as_utc(2026, 6, 1, 0, 0)))
        self.assertTrue(is_open_at(self.venue, _kyiv_as_utc(2026, 6, 1, 23, 59)))
        self.assertEqual(
            get_today_schedule_display(self.venue, _kyiv_as_utc(2026, 6, 1, 14, 0)),
            "Цілодобово",
        )

    def test_midnight_closing_10_00_to_00_00(self):
        self._set_day(Weekday.MONDAY, WorkingHoursMode.HOURS, time(10, 0), time(0, 0))
        self._set_day(Weekday.TUESDAY, WorkingHoursMode.CLOSED)

        self.assertFalse(is_open_at(self.venue, _kyiv_as_utc(2026, 6, 1, 9, 59)))
        self.assertTrue(is_open_at(self.venue, _kyiv_as_utc(2026, 6, 1, 10, 0)))
        self.assertTrue(is_open_at(self.venue, _kyiv_as_utc(2026, 6, 1, 23, 59)))
        # Tuesday 00:00 -> closed (closes_at=00:00 has empty next-day tail)
        self.assertFalse(is_open_at(self.venue, _kyiv_as_utc(2026, 6, 2, 0, 0)))

    def test_manual_pause_and_inactive_venue_override_schedule(self):
        self._set_day(Weekday.MONDAY, WorkingHoursMode.ALL_DAY)
        moment = _kyiv_as_utc(2026, 6, 1, 12, 0)
        self.assertTrue(is_open_at(self.venue, moment))

        self.venue.is_accepting_orders = False
        self.assertFalse(is_open_at(self.venue, moment))
        self.assertIn("призупинено", get_today_schedule_display(self.venue, moment))

        self.venue.is_accepting_orders = True
        self.venue.is_active = False
        self.assertFalse(is_open_at(self.venue, moment))

    def test_dst_transitions_in_kyiv_timezone(self):
        # 2026 Spring forward in Europe/Kyiv: Sunday 2026-03-29 at 03:00 -> 04:00 (UTC+2 -> UTC+3).
        # 2026 Fall back in Europe/Kyiv: Sunday 2026-10-25 at 04:00 -> 03:00 (UTC+3 -> UTC+2).
        self._set_day(Weekday.SATURDAY, WorkingHoursMode.HOURS, time(20, 0), time(5, 0))
        self._set_day(Weekday.SUNDAY, WorkingHoursMode.HOURS, time(9, 0), time(21, 0))

        # Spring forward night:
        # 2026-03-29 00:30 UTC == 02:30 Kyiv (UTC+2) -> open (tail of Sat 20:00-05:00)
        self.assertTrue(
            is_open_at(self.venue, datetime(2026, 3, 29, 0, 30, tzinfo=dt_timezone.utc))
        )
        # 2026-03-29 01:30 UTC == 04:30 Kyiv (UTC+3 after spring jump) -> open (< 05:00)
        self.assertTrue(
            is_open_at(self.venue, datetime(2026, 3, 29, 1, 30, tzinfo=dt_timezone.utc))
        )
        # 2026-03-29 02:00 UTC == 05:00 Kyiv (UTC+3) -> closed
        self.assertFalse(
            is_open_at(self.venue, datetime(2026, 3, 29, 2, 0, tzinfo=dt_timezone.utc))
        )
        # 2026-03-29 06:00 UTC == 09:00 Kyiv (UTC+3) -> open (Sunday opening)
        self.assertTrue(
            is_open_at(self.venue, datetime(2026, 3, 29, 6, 0, tzinfo=dt_timezone.utc))
        )

        # Fall back night:
        # 2026-10-25 02:30 UTC == 04:30 Kyiv (UTC+2 after fall back) -> open (< 05:00)
        self.assertTrue(
            is_open_at(self.venue, datetime(2026, 10, 25, 2, 30, tzinfo=dt_timezone.utc))
        )
        # 2026-10-25 03:00 UTC == 05:00 Kyiv (UTC+2) -> closed
        self.assertFalse(
            is_open_at(self.venue, datetime(2026, 10, 25, 3, 0, tzinfo=dt_timezone.utc))
        )
        # 2026-10-25 07:00 UTC == 09:00 Kyiv (UTC+2) -> open (Sunday opening)
        self.assertTrue(
            is_open_at(self.venue, datetime(2026, 10, 25, 7, 0, tzinfo=dt_timezone.utc))
        )

    def test_missing_rows_treated_as_closed_and_default_hours_helper(self):
        self.assertFalse(is_open_at(self.venue, _kyiv_as_utc(2026, 6, 1, 12, 0)))

        created = create_default_working_hours(self.venue)
        self.assertEqual(len(created), 7)
        self.assertTrue(is_open_at(self.venue, _kyiv_as_utc(2026, 6, 1, 12, 0)))
        self.assertEqual(
            get_today_schedule_display(self.venue, _kyiv_as_utc(2026, 6, 1, 12, 0)),
            "09:00–21:00",
        )
