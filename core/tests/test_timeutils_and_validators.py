"""Tests for core.timeutils, core.validators, core.http, and core.views."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone as dt_timezone
from io import BytesIO
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, SimpleTestCase
from PIL import Image

from core.exceptions import InvalidTransition
from core.http import json_domain_error, json_error, json_ok
from core.timeutils import KYIV_TZ, kyiv_now, to_kyiv
from core.validators import MAX_IMAGE_SIZE_BYTES, validate_image_file, validate_ua_phone
from core.views import error_403, error_404, error_500


def _make_image_file(fmt: str, filename: str, size: tuple[int, int] = (16, 16)) -> SimpleUploadedFile:
    buf = BytesIO()
    img = Image.new("RGB", size, color=(20, 120, 220))
    img.save(buf, format=fmt)
    return SimpleUploadedFile(filename, buf.getvalue(), content_type=f"image/{fmt.lower()}")


class TimeutilsTests(SimpleTestCase):
    def test_kyiv_timezone_and_now(self):
        self.assertEqual(KYIV_TZ, ZoneInfo("Europe/Kyiv"))
        now = kyiv_now()
        self.assertIsNotNone(now.tzinfo)
        self.assertEqual(now.tzinfo, KYIV_TZ)

    def test_to_kyiv_winter_summer_and_dst_transitions(self):
        # Winter (UTC+2)
        winter_utc = datetime(2026, 1, 15, 12, 0, tzinfo=dt_timezone.utc)
        winter_kyiv = to_kyiv(winter_utc)
        self.assertEqual(winter_kyiv.hour, 14)
        self.assertEqual(winter_kyiv.utcoffset(), timedelta(hours=2))

        # Summer (UTC+3)
        summer_utc = datetime(2026, 7, 15, 12, 0, tzinfo=dt_timezone.utc)
        summer_kyiv = to_kyiv(summer_utc)
        self.assertEqual(summer_kyiv.hour, 15)
        self.assertEqual(summer_kyiv.utcoffset(), timedelta(hours=3))

        # Spring forward in Kyiv: 2026-03-29 01:00 UTC -> 04:00 EEST
        before_spring = to_kyiv(datetime(2026, 3, 29, 0, 59, tzinfo=dt_timezone.utc))
        after_spring = to_kyiv(datetime(2026, 3, 29, 1, 0, tzinfo=dt_timezone.utc))
        self.assertEqual((before_spring.hour, before_spring.minute), (2, 59))
        self.assertEqual((after_spring.hour, after_spring.minute), (4, 0))

        # Fall back in Kyiv: 2026-10-25 01:00 UTC -> 03:00 EET
        before_fall = to_kyiv(datetime(2026, 10, 25, 0, 59, tzinfo=dt_timezone.utc))
        after_fall = to_kyiv(datetime(2026, 10, 25, 1, 0, tzinfo=dt_timezone.utc))
        self.assertEqual((before_fall.hour, before_fall.minute), (3, 59))
        self.assertEqual(before_fall.utcoffset(), timedelta(hours=3))
        self.assertEqual((after_fall.hour, after_fall.minute), (3, 0))
        self.assertEqual(after_fall.utcoffset(), timedelta(hours=2))

    def test_to_kyiv_rejects_naive_datetime(self):
        with self.assertRaises(ValueError):
            to_kyiv(datetime(2026, 1, 15, 12, 0))


class ValidatorsTests(SimpleTestCase):
    def test_validate_ua_phone_accepts_valid_numbers(self):
        for valid in ("+380501234567", "+380990000000", "+380671112233"):
            with self.subTest(phone=valid):
                validate_ua_phone(valid)

    def test_validate_ua_phone_rejects_invalid_numbers(self):
        invalid_phones = [
            "",
            "380501234567",
            "0501234567",
            "+38050123456",
            "+3805012345678",
            "+38050abc4567",
            "+380 50 123 45 67",
            "+180501234567",
        ]
        for phone in invalid_phones:
            with self.subTest(phone=phone):
                with self.assertRaises(ValidationError):
                    validate_ua_phone(phone)

    def test_validate_image_file_accepts_jpeg_and_png(self):
        jpeg = _make_image_file("JPEG", "avatar.jpg")
        png = _make_image_file("PNG", "logo.png")
        validate_image_file(jpeg)
        validate_image_file(png)
        # Ensure stream pointer is rewound so Django storage can read the file afterwards.
        self.assertEqual(jpeg.tell(), 0)
        self.assertEqual(png.tell(), 0)

    def test_validate_image_file_rejects_non_image_and_unsupported_format(self):
        fake_jpg = SimpleUploadedFile("fake.jpg", b"not an image at all", content_type="image/jpeg")
        with self.assertRaises(ValidationError):
            validate_image_file(fake_jpg)

        gif = _make_image_file("GIF", "anim.gif")
        with self.assertRaises(ValidationError):
            validate_image_file(gif)

    def test_validate_image_file_rejects_oversized_file(self):
        oversized = SimpleUploadedFile(
            "huge.png",
            b"\x89PNG\r\n\x1a\n" + (b"\x00" * MAX_IMAGE_SIZE_BYTES),
            content_type="image/png",
        )
        with self.assertRaises(ValidationError):
            validate_image_file(oversized)


class HttpAndErrorViewsTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def test_json_helpers(self):
        ok_resp = json_ok({"status": "ready"}, message="Готово")
        self.assertEqual(ok_resp.status_code, 200)
        self.assertEqual(
            json.loads(ok_resp.content),
            {"ok": True, "message": "Готово", "data": {"status": "ready"}},
        )

        err_resp = json_error("invalid_input", "Помилка", status=422)
        self.assertEqual(err_resp.status_code, 422)
        self.assertEqual(
            json.loads(err_resp.content),
            {"ok": False, "error": {"code": "invalid_input", "message": "Помилка"}},
        )

        dom_resp = json_domain_error(InvalidTransition())
        self.assertEqual(dom_resp.status_code, 409)
        body = json.loads(dom_resp.content)
        self.assertFalse(body["ok"])
        self.assertEqual(body["error"]["code"], "invalid_transition")

    def test_error_handlers_return_html_and_json(self):
        for handler, expected_status in (
            (error_403, 403),
            (error_404, 404),
            (error_500, 500),
        ):
            html_req = self.factory.get("/missing/")
            html_req.user = type("Anon", (), {"is_authenticated": False})()
            html_resp = handler(html_req)
            self.assertEqual(html_resp.status_code, expected_status)
            self.assertIn("text/html", html_resp["Content-Type"])

            ajax_req = self.factory.get(
                "/missing/",
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )
            ajax_resp = handler(ajax_req)
            self.assertEqual(ajax_resp.status_code, expected_status)
            payload = json.loads(ajax_resp.content)
            self.assertFalse(payload["ok"])
            self.assertIn("code", payload["error"])
            self.assertIn("message", payload["error"])
