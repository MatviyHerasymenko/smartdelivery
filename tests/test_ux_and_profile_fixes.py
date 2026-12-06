"""Regression tests for profile email editing, paused venue UX, delivery fee minimum, password toggle, and admin UI."""

from __future__ import annotations

from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from accounts.models import CourierTransportType, User
from accounts.services import register_client, register_courier, register_partner, verify_user
from catalog.models import Venue, VenueCategory, Weekday, WorkingHoursMode
from catalog.services import set_accepting_orders, update_working_hours
from core.admin import PlatformSettingsAdminForm
from core.models import PlatformSettings


class UxAndProfileFixesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.category = VenueCategory.objects.create(
            name="Піца",
            slug="pizza",
            is_active=True,
            sort_order=1,
        )
        cls.client_user = register_client(
            email="client.ux@example.com",
            password="StrongPass123!",
            full_name="Клієнт Тест",
            phone="+380671112233",
        )
        cls.other_client = register_client(
            email="other.ux@example.com",
            password="StrongPass123!",
            full_name="Інший Клієнт",
            phone="+380671112244",
        )
        cls.courier_user = register_courier(
            email="courier.ux@example.com",
            password="StrongPass123!",
            full_name="Кур'єр Тест",
            phone="+380671112255",
            transport_type=CourierTransportType.BICYCLE,
        )
        cls.courier_user = verify_user(cls.courier_user)

        cls.partner_user = register_partner(
            email="partner.ux@example.com",
            password="StrongPass123!",
            full_name="Партнер Тест",
            phone="+380671112266",
            venue_data={
                "name": "Тестова Піца",
                "category": cls.category,
                "phone": "+380671112277",
                "address_text": "м. Київ, вул. Хрещатик, 10",
                "latitude": Decimal("50.450100"),
                "longitude": Decimal("30.523400"),
            },
        )
        cls.partner_user = verify_user(cls.partner_user)
        cls.venue = Venue.objects.get(owner=cls.partner_user)
        update_working_hours(
            cls.venue,
            actor=cls.partner_user,
            schedule_entries=[
                {
                    "weekday": day,
                    "mode": WorkingHoursMode.ALL_DAY,
                    "opens_at": None,
                    "closes_at": None,
                }
                for day in Weekday.values
            ],
        )

    def test_client_can_edit_email_and_rejects_duplicate(self):
        self.client.force_login(self.client_user)
        resp = self.client.post(
            reverse("accounts:client_profile"),
            {
                "full_name": "Клієнт Оновлений",
                "email": "new.client.ux@example.com",
                "phone": "+380671112233",
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.client_user.refresh_from_db()
        self.assertEqual(self.client_user.email, "new.client.ux@example.com")

        # Duplicate email (case-insensitive) must be rejected
        resp_dup = self.client.post(
            reverse("accounts:client_profile"),
            {
                "full_name": "Клієнт Оновлений",
                "email": "OTHER.UX@example.com",
                "phone": "+380671112233",
            },
        )
        self.assertEqual(resp_dup.status_code, 200)
        self.client_user.refresh_from_db()
        self.assertEqual(self.client_user.email, "new.client.ux@example.com")

    def test_courier_can_edit_email(self):
        self.client.force_login(self.courier_user)
        resp = self.client.post(
            reverse("accounts:courier_profile"),
            {
                "full_name": "Кур'єр Оновлений",
                "email": "new.courier.ux@example.com",
                "phone": "+380671112255",
                "transport_type": CourierTransportType.BICYCLE,
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.courier_user.refresh_from_db()
        self.assertEqual(self.courier_user.email, "new.courier.ux@example.com")

    def test_partner_can_edit_email(self):
        self.client.force_login(self.partner_user)
        resp = self.client.post(
            reverse("accounts:partner_account_profile"),
            {
                "full_name": "Партнер Оновлений",
                "email": "new.partner.ux@example.com",
                "phone": "+380671112266",
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.partner_user.refresh_from_db()
        self.assertEqual(self.partner_user.email, "new.partner.ux@example.com")

    def test_paused_venue_shows_paused_badge_instead_of_closed(self):
        set_accepting_orders(
            self.venue,
            actor=self.partner_user,
            is_accepting_orders=False,
        )
        resp_home = self.client.get(reverse("catalog:home"))
        self.assertEqual(resp_home.status_code, 200)
        self.assertContains(resp_home, "Прийом призупинено")

        resp_detail = self.client.get(
            reverse("catalog:venue_detail", kwargs={"venue_id": self.venue.pk})
        )
        self.assertEqual(resp_detail.status_code, 200)
        self.assertContains(resp_detail, "Прийом призупинено")
        self.assertContains(resp_detail, "тимчасово призупинив прийом нових замовлень")

    def test_partner_pages_have_no_duplicate_nav_and_single_pause_control(self):
        self.client.force_login(self.partner_user)
        resp_dash = self.client.get(reverse("orders:partner_dashboard"))
        self.assertEqual(resp_dash.status_code, 200)
        self.assertNotContains(resp_dash, 'aria-label="Навігація партнера"')
        self.assertContains(resp_dash, "Архів замовлень")

        resp_sched = self.client.get(reverse("catalog:partner_schedule"))
        self.assertEqual(resp_sched.status_code, 200)
        self.assertNotContains(resp_sched, 'aria-label="Навігація партнера"')
        self.assertNotContains(resp_sched, "partner_toggle_accepting")

    def test_platform_settings_admin_form_requires_positive_min_delivery_fee(self):
        settings_obj = PlatformSettings.load()
        form = PlatformSettingsAdminForm(
            data={
                "commission_percent": "15.00",
                "delivery_base_fee": "0.00",
                "delivery_fee_per_km": "10.00",
                "max_delivery_distance_km": "15.00",
                "partner_confirm_timeout_min": "10",
                "courier_search_timeout_min": "30",
                "courier_cash_limit": "2000.00",
                "require_delivery_pin": "on",
            },
            instance=settings_obj,
        )
        self.assertFalse(form.is_valid())
        self.assertIn("delivery_base_fee", form.errors)

    def test_login_page_has_password_visibility_toggle(self):
        resp = self.client.get(reverse("accounts:login"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "sd-password-toggle")
        self.assertContains(resp, "Показати пароль")

    def test_courier_queue_legend_shows_courier_position(self):
        self.client.force_login(self.courier_user)
        resp = self.client.get(reverse("courier:queue"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Ваша позиція")

    def test_admin_pages_render_custom_css_without_duplicate_analytics_card(self):
        admin_user = User.objects.create_superuser(
            email="admin.ux@example.com",
            password="StrongPass123!",
            full_name="Адмін Тест",
        )
        self.client.force_login(admin_user)
        resp_index = self.client.get(reverse("admin:index"))
        self.assertEqual(resp_index.status_code, 200)
        self.assertContains(resp_index, "admin_custom.css")
        self.assertNotContains(resp_index, "Фінансова аналітика платформи")
        self.assertContains(resp_index, "Фінансова аналітика (7 метрик)")

        resp_summary = self.client.get(reverse("admin:finance_platform_summary"))
        self.assertEqual(resp_summary.status_code, 200)
        self.assertContains(resp_summary, "sd-admin-btn-row")
