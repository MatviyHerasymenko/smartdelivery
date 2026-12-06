"""PostgreSQL tests for singleton PlatformSettings and its CHECK constraints."""

from __future__ import annotations

from decimal import Decimal

from django.db import IntegrityError, transaction
from django.test import TestCase

from core.models import PlatformSettings


class PlatformSettingsTests(TestCase):
    def test_load_returns_singleton_with_defaults(self):
        first = PlatformSettings.load()
        second = PlatformSettings.load()

        self.assertEqual(first.pk, 1)
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(PlatformSettings.objects.count(), 1)
        self.assertEqual(first.commission_percent, Decimal("15.00"))
        self.assertEqual(first.delivery_base_fee, Decimal("40.00"))
        self.assertEqual(first.delivery_fee_per_km, Decimal("10.00"))
        self.assertEqual(first.max_delivery_distance_km, Decimal("15.00"))
        self.assertEqual(first.partner_confirm_timeout_min, 10)
        self.assertEqual(first.courier_search_timeout_min, 30)
        self.assertEqual(first.courier_cash_limit, Decimal("2000.00"))

    def test_singleton_check_rejects_id_other_than_one(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                PlatformSettings.objects.create(id=2)

    def test_commission_percent_check_rejects_out_of_range(self):
        settings_obj = PlatformSettings.load()

        for bad_value in (Decimal("-0.01"), Decimal("100.01")):
            with self.subTest(commission_percent=bad_value):
                with self.assertRaises(IntegrityError):
                    with transaction.atomic():
                        PlatformSettings.objects.filter(pk=settings_obj.pk).update(
                            commission_percent=bad_value
                        )

    def test_commission_percent_accepts_boundaries(self):
        settings_obj = PlatformSettings.load()
        for good_value in (Decimal("0.00"), Decimal("100.00")):
            PlatformSettings.objects.filter(pk=settings_obj.pk).update(
                commission_percent=good_value
            )
            settings_obj.refresh_from_db()
            self.assertEqual(settings_obj.commission_percent, good_value)

    def test_fees_and_cash_limit_reject_negative_values(self):
        settings_obj = PlatformSettings.load()
        for field in ("delivery_base_fee", "delivery_fee_per_km", "courier_cash_limit"):
            with self.subTest(field=field):
                with self.assertRaises(IntegrityError):
                    with transaction.atomic():
                        PlatformSettings.objects.filter(pk=settings_obj.pk).update(
                            **{field: Decimal("-0.01")}
                        )

    def test_max_delivery_distance_must_be_positive(self):
        settings_obj = PlatformSettings.load()
        for bad_distance in (Decimal("0.00"), Decimal("-1.00")):
            with self.subTest(max_delivery_distance_km=bad_distance):
                with self.assertRaises(IntegrityError):
                    with transaction.atomic():
                        PlatformSettings.objects.filter(pk=settings_obj.pk).update(
                            max_delivery_distance_km=bad_distance
                        )

    def test_timeouts_must_be_between_1_and_1440(self):
        settings_obj = PlatformSettings.load()
        for field in ("partner_confirm_timeout_min", "courier_search_timeout_min"):
            for bad_timeout in (0, 1441):
                with self.subTest(field=field, timeout=bad_timeout):
                    with self.assertRaises(IntegrityError):
                        with transaction.atomic():
                            PlatformSettings.objects.filter(pk=settings_obj.pk).update(
                                **{field: bad_timeout}
                            )

        # Boundary values 1 and 1440 must be accepted.
        PlatformSettings.objects.filter(pk=settings_obj.pk).update(
            partner_confirm_timeout_min=1,
            courier_search_timeout_min=1440,
        )
        settings_obj.refresh_from_db()
        self.assertEqual(settings_obj.partner_confirm_timeout_min, 1)
        self.assertEqual(settings_obj.courier_search_timeout_min, 1440)
