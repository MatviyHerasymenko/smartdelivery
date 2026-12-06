"""PostgreSQL model and constraint tests for accounts (Stage 1)."""

from __future__ import annotations

import io
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.utils import timezone
from PIL import Image

from accounts.models import ClientProfile, CourierProfile, CourierTransportType, User, UserRole
from core.validators import MAX_IMAGE_SIZE_BYTES, validate_image_file


def _make_image_file(fmt: str = "PNG", name: str = "avatar.png") -> SimpleUploadedFile:
    buf = io.BytesIO()
    img = Image.new("RGB", (32, 32), color=(40, 120, 220))
    img.save(buf, format=fmt)
    content_type = "image/png" if fmt == "PNG" else "image/jpeg"
    return SimpleUploadedFile(name, buf.getvalue(), content_type=content_type)


class UserConstraintTests(TestCase):
    def test_case_insensitive_email_unique_constraint(self):
        User.objects.create(
            email="Mixed.Case@Example.com",
            full_name="Тест Користувач",
            role=UserRole.CLIENT,
            is_verified=True,
            verified_at=timezone.now(),
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                User.objects.create(
                    email="mixed.case@example.com",
                    full_name="Інший Користувач",
                    role=UserRole.CLIENT,
                    is_verified=True,
                    verified_at=timezone.now(),
                )

    def test_invalid_role_blocked_by_db_check(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                User.objects.create(
                    email="badrole@example.com",
                    full_name="Погана Роль",
                    role="supermanager",
                    is_verified=False,
                )

    def test_invalid_phone_format_blocked_by_db_check(self):
        for bad_phone in ("0501234567", "+3805012345", "+38050123456a", "+441234567890"):
            with self.subTest(bad_phone=bad_phone):
                with self.assertRaises(IntegrityError):
                    with transaction.atomic():
                        User.objects.create(
                            email=f"phone_{abs(hash(bad_phone))}@example.com",
                            full_name="Телефон Тест",
                            phone=bad_phone,
                            role=UserRole.CLIENT,
                            is_verified=True,
                            verified_at=timezone.now(),
                        )

    def test_valid_empty_and_ua_phone_allowed(self):
        u1 = User.objects.create_user(
            email="emptyphone@example.com",
            password="StrongPassword123!",
            full_name="Без Телефону",
            phone="",
        )
        u2 = User.objects.create_user(
            email="validphone@example.com",
            password="StrongPassword123!",
            full_name="З Телефоном",
            phone="+380671234567",
        )
        self.assertEqual(u1.phone, "")
        self.assertEqual(u2.phone, "+380671234567")

    def test_is_staff_forbidden_for_non_admin_roles(self):
        for role in (UserRole.CLIENT, UserRole.PARTNER, UserRole.COURIER):
            with self.subTest(role=role):
                with self.assertRaises(IntegrityError):
                    with transaction.atomic():
                        User.objects.create(
                            email=f"staff_{role}@example.com",
                            full_name="Не Адмін",
                            role=role,
                            is_staff=True,
                            is_verified=False,
                        )

    def test_is_verified_requires_verified_at(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                User.objects.create(
                    email="noverifiedat@example.com",
                    full_name="Без Дати Верифікації",
                    role=UserRole.PARTNER,
                    is_verified=True,
                    verified_at=None,
                )

    def test_create_superuser_sets_admin_defaults(self):
        admin = User.objects.create_superuser(
            email="ADMIN@SmartDelivery.UA",
            password="AdminStrongPassword123!",
            full_name="Головний Адмін",
        )
        self.assertEqual(admin.email, "admin@smartdelivery.ua")
        self.assertEqual(admin.role, UserRole.ADMIN)
        self.assertTrue(admin.is_staff)
        self.assertTrue(admin.is_superuser)
        self.assertTrue(admin.is_verified)
        self.assertIsNotNone(admin.verified_at)

    def test_avatar_validator_accepts_jpeg_png_and_rejects_invalid(self):
        validate_image_file(_make_image_file("JPEG", "ok.jpg"))
        validate_image_file(_make_image_file("PNG", "ok.png"))

        gif_buf = io.BytesIO()
        Image.new("RGB", (16, 16)).save(gif_buf, format="GIF")
        gif_file = SimpleUploadedFile("bad.gif", gif_buf.getvalue(), content_type="image/gif")
        with self.assertRaises(ValidationError):
            validate_image_file(gif_file)

        text_file = SimpleUploadedFile("fake.jpg", b"not an image", content_type="image/jpeg")
        with self.assertRaises(ValidationError):
            validate_image_file(text_file)

        oversized = SimpleUploadedFile(
            "big.png",
            b"\x89PNG\r\n\x1a\n" + b"\x00" * (MAX_IMAGE_SIZE_BYTES + 1),
            content_type="image/png",
        )
        with self.assertRaises(ValidationError):
            validate_image_file(oversized)


class ClientProfileConstraintTests(TestCase):
    def setUp(self):
        self.client_user = User.objects.create_user(
            email="client.profile@example.com",
            password="StrongPassword123!",
            full_name="Клієнт Тест",
            role=UserRole.CLIENT,
        )

    def test_client_profile_allows_both_null_and_valid_pair(self):
        profile = ClientProfile.objects.create(user=self.client_user)
        self.assertEqual(profile.pk, self.client_user.pk)
        self.assertIsNone(profile.delivery_lat)
        self.assertIsNone(profile.delivery_lng)

        profile.delivery_lat = Decimal("50.450100")
        profile.delivery_lng = Decimal("30.523400")
        profile.delivery_address_text = "м. Київ, Майдан Незалежності"
        profile.save()
        profile.refresh_from_db()
        self.assertEqual(profile.delivery_lat, Decimal("50.450100"))
        self.assertEqual(profile.delivery_lng, Decimal("30.523400"))

    def test_unpaired_coordinates_blocked_by_db_check(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ClientProfile.objects.create(
                    user=self.client_user,
                    delivery_lat=Decimal("50.450100"),
                    delivery_lng=None,
                )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ClientProfile.objects.create(
                    user=self.client_user,
                    delivery_lat=None,
                    delivery_lng=Decimal("30.523400"),
                )

    def test_out_of_range_coordinates_blocked_by_db_check(self):
        for lat, lng in (
            (Decimal("90.000001"), Decimal("30.000000")),
            (Decimal("-90.000001"), Decimal("30.000000")),
            (Decimal("50.000000"), Decimal("180.000001")),
            (Decimal("50.000000"), Decimal("-180.000001")),
        ):
            with self.subTest(lat=lat, lng=lng):
                with self.assertRaises(IntegrityError):
                    with transaction.atomic():
                        ClientProfile.objects.create(
                            user=self.client_user,
                            delivery_lat=lat,
                            delivery_lng=lng,
                        )


class CourierProfileConstraintTests(TestCase):
    def setUp(self):
        self.courier_user = User.objects.create_user(
            email="courier.profile@example.com",
            password="StrongPassword123!",
            full_name="Кур'єр Тест",
            phone="+380631112233",
            role=UserRole.COURIER,
        )

    def test_valid_transport_types_accepted(self):
        for idx, transport in enumerate(CourierTransportType.values):
            user = User.objects.create_user(
                email=f"courier_{idx}@example.com",
                password="StrongPassword123!",
                full_name=f"Кур'єр {idx}",
                phone=f"+38063111223{idx}",
                role=UserRole.COURIER,
            )
            profile = CourierProfile.objects.create(user=user, transport_type=transport)
            self.assertEqual(profile.pk, user.pk)
            self.assertFalse(profile.is_online)
            self.assertIsNone(profile.online_changed_at)

    def test_invalid_transport_type_blocked_by_db_check(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                CourierProfile.objects.create(
                    user=self.courier_user,
                    transport_type="helicopter",
                )
