"""Authentication, registration, profile editing, and admin action tests (Stage 1)."""

from __future__ import annotations

import io
import shutil
import tempfile
from decimal import Decimal

from django.contrib.admin.sites import AdminSite
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from accounts.admin import UserAdmin
from accounts.models import ClientProfile, CourierProfile, CourierTransportType, User, UserRole
from accounts.services import (
    register_client,
    register_courier,
    register_partner,
    set_user_active,
    update_client_delivery_address,
    verify_user,
)
from core.exceptions import ValidationFailed


def _make_png(name: str = "avatar.png") -> SimpleUploadedFile:
    buf = io.BytesIO()
    Image.new("RGB", (40, 40), color=(20, 150, 90)).save(buf, format="PNG")
    return SimpleUploadedFile(name, buf.getvalue(), content_type="image/png")


class RegistrationTests(TestCase):
    def test_register_client_via_http_verifies_immediately_and_hashes_password(self):
        resp = self.client.post(
            reverse("accounts:register"),
            data={
                "role": UserRole.CLIENT,
                "email": "Client.New@Example.com",
                "full_name": "Олена Коваленко",
                "phone": "+380501112233",
                "password1": "ValidPass123!",
                "password2": "ValidPass123!",
                "accept_terms": "on",
            },
        )
        self.assertRedirects(resp, reverse("home"))

        user = User.objects.get(email="client.new@example.com")
        self.assertEqual(user.role, UserRole.CLIENT)
        self.assertTrue(user.is_verified)
        self.assertIsNotNone(user.verified_at)
        self.assertTrue(user.password.startswith("pbkdf2_sha256$"))
        self.assertTrue(ClientProfile.objects.filter(user=user).exists())

    def test_register_partner_via_http_requires_verification(self):
        resp = self.client.post(
            reverse("accounts:register"),
            data={
                "role": UserRole.PARTNER,
                "email": "partner@example.com",
                "full_name": "Піцерія Неаполь",
                "phone": "+380671112233",
                "password1": "ValidPass123!",
                "password2": "ValidPass123!",
                "accept_terms": "on",
            },
        )
        self.assertRedirects(resp, reverse("accounts:pending_verification"))

        user = User.objects.get(email="partner@example.com")
        self.assertEqual(user.role, UserRole.PARTNER)
        self.assertFalse(user.is_verified)
        self.assertIsNone(user.verified_at)
        self.assertTrue(user.password.startswith("pbkdf2_sha256$"))

    def test_register_partner_extension_point_is_atomic(self):
        captured: dict[str, object] = {}

        def fake_venue_creator(owner: User, venue_data: dict):
            captured["owner_id"] = owner.pk
            captured["name"] = venue_data["name"]

        partner = register_partner(
            email="partner.hook@example.com",
            password="ValidPass123!",
            full_name="Партнер Хук",
            venue_data={"name": "Кафе Київ"},
            venue_creator=fake_venue_creator,
        )
        self.assertEqual(captured["owner_id"], partner.pk)
        self.assertEqual(captured["name"], "Кафе Київ")

        def failing_venue_creator(owner: User, venue_data: dict):
            raise ValidationFailed("Невалідні дані закладу.")

        with self.assertRaises(ValidationFailed):
            register_partner(
                email="partner.rollback@example.com",
                password="ValidPass123!",
                full_name="Партнер Відкат",
                venue_data={"name": "Помилка"},
                venue_creator=failing_venue_creator,
            )
        self.assertFalse(User.objects.filter(email="partner.rollback@example.com").exists())

    def test_register_courier_via_http_creates_unverified_profile(self):
        resp = self.client.post(
            reverse("accounts:register"),
            data={
                "role": UserRole.COURIER,
                "email": "courier@example.com",
                "full_name": "Максим Доставка",
                "phone": "+380931112233",
                "transport_type": CourierTransportType.BICYCLE,
                "password1": "ValidPass123!",
                "password2": "ValidPass123!",
                "accept_terms": "on",
            },
        )
        self.assertRedirects(resp, reverse("accounts:pending_verification"))

        user = User.objects.get(email="courier@example.com")
        self.assertEqual(user.role, UserRole.COURIER)
        self.assertFalse(user.is_verified)
        self.assertIsNone(user.verified_at)
        profile = CourierProfile.objects.get(user=user)
        self.assertEqual(profile.transport_type, CourierTransportType.BICYCLE)
        self.assertFalse(profile.is_online)

    def test_short_password_rejected_on_form_and_service(self):
        resp = self.client.post(
            reverse("accounts:register"),
            data={
                "role": UserRole.CLIENT,
                "email": "short@example.com",
                "full_name": "Короткий Пароль",
                "password1": "Ab1!567",
                "password2": "Ab1!567",
                "accept_terms": "on",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(User.objects.filter(email="short@example.com").exists())

        with self.assertRaises(ValidationFailed):
            register_client(
                email="short2@example.com",
                password="Ab1!567",
                full_name="Короткий Пароль",
            )

    def test_registration_requires_terms_and_unique_email_ci(self):
        register_client(
            email="exists@example.com",
            password="ValidPass123!",
            full_name="Існуючий Клієнт",
        )
        resp_no_terms = self.client.post(
            reverse("accounts:register"),
            data={
                "role": UserRole.CLIENT,
                "email": "fresh@example.com",
                "full_name": "Новий",
                "password1": "ValidPass123!",
                "password2": "ValidPass123!",
            },
        )
        self.assertEqual(resp_no_terms.status_code, 200)
        self.assertFalse(User.objects.filter(email="fresh@example.com").exists())

        resp_dup = self.client.post(
            reverse("accounts:register"),
            data={
                "role": UserRole.CLIENT,
                "email": "EXISTS@example.com",
                "full_name": "Дубль",
                "password1": "ValidPass123!",
                "password2": "ValidPass123!",
                "accept_terms": "on",
            },
        )
        self.assertEqual(resp_dup.status_code, 200)
        self.assertEqual(User.objects.filter(email__iexact="exists@example.com").count(), 1)


class LoginLogoutAndRedirectTests(TestCase):
    def setUp(self):
        self.password = "ValidPass123!"
        self.client_user = register_client(
            email="c@example.com",
            password=self.password,
            full_name="Клієнт",
        )
        self.partner_user = register_partner(
            email="p@example.com",
            password=self.password,
            full_name="Партнер",
        )
        self.courier_user = register_courier(
            email="k@example.com",
            password=self.password,
            full_name="Кур'єр",
            phone="+380671234567",
            transport_type=CourierTransportType.SCOOTER,
        )
        self.admin_user = User.objects.create_superuser(
            email="a@example.com",
            password=self.password,
            full_name="Адмін",
        )

    def test_login_error_does_not_disclose_which_field_failed(self):
        resp_bad_email = self.client.post(
            reverse("accounts:login"),
            data={"email": "nobody@example.com", "password": self.password},
        )
        resp_bad_pass = self.client.post(
            reverse("accounts:login"),
            data={"email": self.client_user.email, "password": "WrongPassword999!"},
        )
        self.assertEqual(resp_bad_email.status_code, 200)
        self.assertEqual(resp_bad_pass.status_code, 200)
        self.assertEqual(
            list(resp_bad_email.context["form"].non_field_errors()),
            list(resp_bad_pass.context["form"].non_field_errors()),
        )
        self.assertIn("Невірна електронна пошта або пароль.", resp_bad_pass.content.decode())

    def test_post_login_redirects_according_to_role_and_verification(self):
        cases = [
            (self.client_user, reverse("home")),
            (self.partner_user, reverse("accounts:pending_verification")),
            (self.courier_user, reverse("accounts:pending_verification")),
            (self.admin_user, "/admin/"),
        ]
        for user, expected_url in cases:
            with self.subTest(role=user.role, verified=user.is_verified):
                self.client.logout()
                resp = self.client.post(
                    reverse("accounts:login"),
                    data={"email": user.email.upper(), "password": self.password},
                )
                self.assertRedirects(resp, expected_url, fetch_redirect_response=False)

        # Verify partner and courier -> now redirect to their workspaces.
        verify_user(self.partner_user, actor=self.admin_user)
        verify_user(self.courier_user, actor=self.admin_user)

        self.client.logout()
        resp_partner = self.client.post(
            reverse("accounts:login"),
            data={"email": self.partner_user.email, "password": self.password},
        )
        self.assertRedirects(resp_partner, reverse("orders:partner_dashboard"))

        self.client.logout()
        resp_courier = self.client.post(
            reverse("accounts:login"),
            data={"email": self.courier_user.email, "password": self.password},
        )
        self.assertRedirects(resp_courier, reverse("courier:queue"))

    def test_inactive_user_cannot_login(self):
        set_user_active(self.client_user, is_active=False, actor=self.admin_user)
        resp = self.client.post(
            reverse("accounts:login"),
            data={"email": self.client_user.email, "password": self.password},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_logout_requires_post(self):
        self.client.force_login(self.client_user)
        resp_get = self.client.get(reverse("accounts:logout"))
        self.assertEqual(resp_get.status_code, 405)
        self.assertIn("_auth_user_id", self.client.session)

        resp_post = self.client.post(reverse("accounts:logout"))
        self.assertRedirects(resp_post, "/")
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_unverified_partner_and_courier_see_pending_verification_page(self):
        for user in (self.partner_user, self.courier_user):
            with self.subTest(role=user.role):
                self.client.force_login(user)
                resp = self.client.get(reverse("accounts:pending_verification"))
                self.assertEqual(resp.status_code, 200)
                self.assertContains(resp, "Очікує верифікації")


class ProfileAndAdminTests(TestCase):
    def setUp(self):
        self.temp_media = tempfile.mkdtemp()
        self.password = "ValidPass123!"
        self.client_user = register_client(
            email="profile.client@example.com",
            password=self.password,
            full_name="Іван Клієнт",
        )
        self.courier_user = register_courier(
            email="profile.courier@example.com",
            password=self.password,
            full_name="Олег Кур'єр",
            phone="+380671112233",
            transport_type=CourierTransportType.FOOT,
        )
        self.admin_user = User.objects.create_superuser(
            email="profile.admin@example.com",
            password=self.password,
            full_name="Адміністратор",
        )

    def tearDown(self):
        shutil.rmtree(self.temp_media, ignore_errors=True)

    def test_client_profile_and_address_updates(self):
        with override_settings(MEDIA_ROOT=self.temp_media):
            self.client.force_login(self.client_user)
            resp = self.client.post(
                reverse("accounts:client_profile"),
                data={
                    "full_name": "Іван Оновлений",
                    "phone": "+380509998877",
                    "avatar": _make_png(),
                },
            )
            self.assertRedirects(resp, reverse("accounts:client_profile"))
            self.client_user.refresh_from_db()
            self.assertEqual(self.client_user.full_name, "Іван Оновлений")
            self.assertEqual(self.client_user.phone, "+380509998877")
            self.assertTrue(bool(self.client_user.avatar))

            resp_addr = self.client.post(
                reverse("accounts:client_delivery_address"),
                data={
                    "delivery_address_text": "м. Київ, вул. Хрещатик, 1",
                    "delivery_lat": "50.450100",
                    "delivery_lng": "30.523400",
                },
            )
            self.assertRedirects(resp_addr, reverse("accounts:client_profile"))
            profile = ClientProfile.objects.get(user=self.client_user)
            self.assertEqual(profile.delivery_lat, Decimal("50.450100"))
            self.assertEqual(profile.delivery_lng, Decimal("30.523400"))

            # Unpaired coords rejected
            with self.assertRaises(ValidationFailed):
                update_client_delivery_address(
                    self.client_user,
                    delivery_lat=Decimal("50.450100"),
                    delivery_lng=None,
                )

    def test_verified_courier_profile_update(self):
        verify_user(self.courier_user, actor=self.admin_user)
        self.client.force_login(self.courier_user)
        resp = self.client.post(
            reverse("accounts:courier_profile"),
            data={
                "full_name": "Олег Авто",
                "phone": "+380679998877",
                "transport_type": CourierTransportType.CAR,
            },
        )
        self.assertRedirects(resp, reverse("accounts:courier_profile"))
        self.courier_user.refresh_from_db()
        profile = CourierProfile.objects.get(user=self.courier_user)
        self.assertEqual(self.courier_user.full_name, "Олег Авто")
        self.assertEqual(self.courier_user.phone, "+380679998877")
        self.assertEqual(profile.transport_type, CourierTransportType.CAR)

    def test_user_admin_readonly_verification_and_custom_actions(self):
        model_admin = UserAdmin(User, AdminSite())
        self.assertIn("is_verified", model_admin.readonly_fields)
        self.assertIn("verified_at", model_admin.readonly_fields)

        self.client.force_login(self.admin_user)

        # Direct POST to change form cannot modify is_verified
        change_url = reverse("admin:accounts_user_change", args=[self.courier_user.pk])
        resp = self.client.post(
            change_url,
            data={
                "email": self.courier_user.email,
                "full_name": self.courier_user.full_name,
                "phone": self.courier_user.phone,
                "role": self.courier_user.role,
                "is_active": "on",
                "is_verified": "on",
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.courier_user.refresh_from_db()
        self.assertFalse(self.courier_user.is_verified)
        self.assertIsNone(self.courier_user.verified_at)

        # Custom action verifies user through accounts.services.verify_user
        changelist_url = reverse("admin:accounts_user_changelist")
        resp_verify = self.client.post(
            changelist_url,
            data={
                "action": "action_verify_users",
                "_selected_action": [str(self.courier_user.pk)],
            },
        )
        self.assertEqual(resp_verify.status_code, 302)
        self.courier_user.refresh_from_db()
        self.assertTrue(self.courier_user.is_verified)
        self.assertIsNotNone(self.courier_user.verified_at)

        # Custom action deactivates & reactivates user
        self.client.post(
            changelist_url,
            data={
                "action": "action_deactivate_users",
                "_selected_action": [str(self.courier_user.pk)],
            },
        )
        self.courier_user.refresh_from_db()
        self.assertFalse(self.courier_user.is_active)

        self.client.post(
            changelist_url,
            data={
                "action": "action_activate_users",
                "_selected_action": [str(self.courier_user.pk)],
            },
        )
        self.courier_user.refresh_from_db()
        self.assertTrue(self.courier_user.is_active)

        # Admin cannot deactivate themselves via custom action
        self.client.post(
            changelist_url,
            data={
                "action": "action_deactivate_users",
                "_selected_action": [str(self.admin_user.pk)],
            },
        )
        self.admin_user.refresh_from_db()
        self.assertTrue(self.admin_user.is_active)
