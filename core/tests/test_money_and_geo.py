"""Tests for core.money and core.geo (Decimal rounding and Haversine distance)."""

from __future__ import annotations

from decimal import Decimal

from django.test import SimpleTestCase

from core.exceptions import ValidationFailed
from core.geo import haversine_km, validate_coordinates
from core.money import MONEY_ZERO, money, q2


class MoneyUtilsTests(SimpleTestCase):
    def test_q2_round_half_up_cases(self):
        self.assertEqual(q2(Decimal("0.005")), Decimal("0.01"))
        self.assertEqual(q2(Decimal("49.9995")), Decimal("50.00"))
        self.assertEqual(q2(Decimal("12.344")), Decimal("12.34"))
        self.assertEqual(q2(Decimal("12.345")), Decimal("12.35"))
        self.assertEqual(q2("100"), Decimal("100.00"))
        self.assertEqual(q2(42), Decimal("42.00"))
        self.assertEqual(q2(Decimal("-0.001")), MONEY_ZERO)

    def test_money_forbids_float_and_bool(self):
        for bad_input in (0.1, 10.0, True, False, None, [1]):
            with self.subTest(bad_input=bad_input):
                with self.assertRaises(TypeError):
                    money(bad_input)
                with self.assertRaises(TypeError):
                    q2(bad_input)

    def test_money_rejects_invalid_and_non_finite_values(self):
        for bad_value in ("not-a-number", Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity")):
            with self.subTest(bad_value=bad_value):
                with self.assertRaises(ValueError):
                    money(bad_value)


class GeoUtilsTests(SimpleTestCase):
    def test_haversine_zero_for_identical_points(self):
        dist = haversine_km(
            Decimal("50.450100"),
            Decimal("30.523400"),
            Decimal("50.450100"),
            Decimal("30.523400"),
        )
        self.assertEqual(dist, Decimal("0.00"))

    def test_haversine_kyiv_maidan_to_kpi(self):
        # Maidan Nezalezhnosti -> KPI main building (Corpus 1)
        maidan = (Decimal("50.450100"), Decimal("30.523400"))
        kpi = (Decimal("50.449600"), Decimal("30.461300"))

        dist_ab = haversine_km(maidan[0], maidan[1], kpi[0], kpi[1])
        dist_ba = haversine_km(kpi[0], kpi[1], maidan[0], maidan[1])

        self.assertIsInstance(dist_ab, Decimal)
        self.assertEqual(dist_ab, dist_ba)
        self.assertGreaterEqual(dist_ab, Decimal("4.30"))
        self.assertLessEqual(dist_ab, Decimal("4.50"))

    def test_validate_coordinates_rejects_out_of_range_and_invalid(self):
        invalid_pairs = [
            (-90.000001, 30.0),
            (90.000001, 30.0),
            (50.0, -180.000001),
            (50.0, 180.000001),
            (float("nan"), 30.0),
            (50.0, float("inf")),
            (None, 30.0),
            (True, 30.0),
            ("bad", "30.0"),
        ]
        for lat, lng in invalid_pairs:
            with self.subTest(lat=lat, lng=lng):
                with self.assertRaises(ValidationFailed):
                    validate_coordinates(lat, lng)
                with self.assertRaises(ValidationFailed):
                    haversine_km(lat, lng, 50.45, 30.52)

    def test_validate_coordinates_accepts_boundaries(self):
        self.assertEqual(
            validate_coordinates("-90", "180"),
            (Decimal("-90"), Decimal("180")),
        )
        self.assertEqual(
            validate_coordinates("90", "-180"),
            (Decimal("90"), Decimal("-180")),
        )
