"""PostgreSQL-compatible unit and HTTP tests for Nominatim geocoding proxy and map picker hooks."""

from __future__ import annotations

from unittest.mock import patch

from django.core.cache import cache
from django.test import Client, TestCase
from django.urls import reverse

from core.geocoding import format_ukrainian_address, reverse_geocode, search_address


class GeocodingServiceAndViewsTests(TestCase):
    def setUp(self) -> None:
        cache.clear()

    def test_format_ukrainian_address(self) -> None:
        formatted = format_ukrainian_address(
            {
                "address": {
                    "road": "вулиця Хрещатик",
                    "house_number": "15",
                    "city": "Київ",
                }
            }
        )
        self.assertEqual(formatted, "вулиця Хрещатик, 15, Київ")

    @patch("core.geocoding._fetch_nominatim_json")
    def test_reverse_geocode_formats_caches_and_handles_fallback(self, mock_fetch) -> None:
        mock_fetch.return_value = {
            "display_name": "15, вулиця Хрещатик, Київ, Україна",
            "address": {
                "road": "вулиця Хрещатик",
                "house_number": "15",
                "city": "Київ",
            },
        }
        res1 = reverse_geocode("50.449500", "30.523400")
        self.assertTrue(res1["found"])
        self.assertFalse(res1["fallback"])
        self.assertEqual(res1["address"], "вулиця Хрещатик, 15, Київ")
        self.assertEqual(mock_fetch.call_count, 1)

        # Second call hits cache
        res2 = reverse_geocode("50.449501", "30.523401")
        self.assertEqual(res2["address"], "вулиця Хрещатик, 15, Київ")
        self.assertEqual(mock_fetch.call_count, 1)

        # Network error falls back gracefully without crashing
        mock_fetch.side_effect = OSError("network down")
        res_err = reverse_geocode("50.460000", "30.510000")
        self.assertFalse(res_err["found"])
        self.assertTrue(res_err["fallback"])
        self.assertEqual(res_err["address"], "")

    @patch("core.geocoding._fetch_nominatim_json")
    def test_search_address_returns_candidates_and_handles_short_query(self, mock_fetch) -> None:
        self.assertEqual(search_address("К")["results"], [])
        mock_fetch.assert_not_called()

        mock_fetch.return_value = [
            {
                "lat": "50.4501",
                "lon": "30.5234",
                "display_name": "Майдан Незалежності, Київ",
                "address": {"road": "Майдан Незалежності", "city": "Київ"},
            }
        ]
        res = search_address("Майдан Незалежності")
        self.assertFalse(res["fallback"])
        self.assertEqual(len(res["results"]), 1)
        self.assertEqual(res["results"][0]["address"], "Майдан Незалежності, Київ")
        self.assertEqual(res["results"][0]["lat"], "50.450100")

    @patch("core.geocoding._fetch_nominatim_json")
    def test_geo_http_endpoints_and_catalog_hooks(self, mock_fetch) -> None:
        mock_fetch.return_value = {
            "address": {"road": "вулиця Політехнічна", "house_number": "1", "city": "Київ"}
        }
        http = Client()

        # Missing or invalid coordinates -> 400 JSON
        bad_missing = http.get(reverse("core:geo_reverse"))
        self.assertEqual(bad_missing.status_code, 400)
        bad_range = http.get(reverse("core:geo_reverse"), {"lat": "999", "lng": "30.5"})
        self.assertEqual(bad_range.status_code, 400)

        # Valid reverse geocode -> 200 JSON
        ok_rev = http.get(reverse("core:geo_reverse"), {"lat": "50.449", "lng": "30.461"})
        self.assertEqual(ok_rev.status_code, 200)
        payload = ok_rev.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["data"]["address"], "вулиця Політехнічна, 1, Київ")

        # Search endpoint -> 200 JSON
        mock_fetch.return_value = []
        ok_src = http.get(reverse("core:geo_search"), {"q": "Хрещатик"})
        self.assertEqual(ok_src.status_code, 200)
        self.assertTrue(ok_src.json()["ok"])

        # Public catalog & register expose reverse/search URLs on map picker
        home_resp = http.get(reverse("catalog:home"))
        self.assertEqual(home_resp.status_code, 200)
        self.assertContains(home_resp, reverse("core:geo_reverse"))
        self.assertContains(home_resp, reverse("core:geo_search"))

        reg_resp = http.get(reverse("accounts:register"))
        self.assertEqual(reg_resp.status_code, 200)
        self.assertContains(reg_resp, reverse("core:geo_reverse"))
        self.assertContains(reg_resp, reverse("core:geo_search"))
