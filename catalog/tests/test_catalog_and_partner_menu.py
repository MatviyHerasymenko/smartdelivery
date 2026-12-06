"""Catalog visibility, distance sorting, partner registration, menu CRUD, and stop-list tests (Stage 2)."""

from __future__ import annotations

import io
import shutil
import tempfile
from datetime import datetime, time, timezone as dt_timezone
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from accounts.models import User, UserRole
from accounts.services import register_client, register_partner, set_user_active, verify_user
from catalog.models import (
    MenuItem,
    MenuSection,
    Modifier,
    ModifierGroup,
    ModifierSelectionType,
    Venue,
    VenueCategory,
    Weekday,
    WorkingHours,
    WorkingHoursMode,
)
from catalog.selectors import list_catalog_venues, visible_venues
from catalog.services import (
    create_menu_item,
    create_menu_section,
    create_modifier,
    create_modifier_group,
    create_venue_for_partner,
)
from core.exceptions import DomainError


def _make_png(name: str = "logo.png") -> SimpleUploadedFile:
    buf = io.BytesIO()
    Image.new("RGB", (48, 48), color=(200, 80, 40)).save(buf, format="PNG")
    return SimpleUploadedFile(name, buf.getvalue(), content_type="image/png")


class CatalogVisibilityAndSearchTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(
            email="cat.admin@example.com",
            password="StrongPassword123!",
            full_name="Адмін Каталогу",
        )
        self.cat_rest = VenueCategory.objects.create(
            name="Ресторани", slug="restaurants", sort_order=1, is_active=True
        )
        self.cat_pharm = VenueCategory.objects.create(
            name="Аптеки", slug="pharmacies", sort_order=2, is_active=True
        )
        self.cat_hidden = VenueCategory.objects.create(
            name="Архів", slug="archive", sort_order=3, is_active=False
        )

        # Verified active restaurant near Maidan (50.4501, 30.5234)
        self.p1 = register_partner(
            email="p1@example.com",
            password="StrongPassword123!",
            full_name="Власник 1",
            venue_data={
                "name": "Піца Майдан",
                "category": self.cat_rest,
                "phone": "+380501112233",
                "address_text": "Майдан Незалежності, 1",
                "latitude": Decimal("50.450500"),
                "longitude": Decimal("30.523800"),
            },
        )
        verify_user(self.p1, actor=self.admin)

        # Verified active pharmacy near KPI (~4.3 km away from Maidan)
        self.p2 = register_partner(
            email="p2@example.com",
            password="StrongPassword123!",
            full_name="Власник 2",
            venue_data={
                "name": "Аптека КПІ",
                "category": self.cat_pharm,
                "phone": "+380501112244",
                "address_text": "пр. Берестейський, 37",
                "latitude": Decimal("50.449600"),
                "longitude": Decimal("30.461700"),
            },
        )
        verify_user(self.p2, actor=self.admin)

        # Unverified partner — must NOT appear in catalog
        self.p_unverified = register_partner(
            email="unverified@example.com",
            password="StrongPassword123!",
            full_name="Неверифікований",
            venue_data={
                "name": "Секретна Піца",
                "category": self.cat_rest,
                "phone": "+380501112255",
                "address_text": "Київ",
                "latitude": Decimal("50.450100"),
                "longitude": Decimal("30.523400"),
            },
        )

        # Verified partner with deactivated venue — must NOT appear
        self.p_inactive_venue = register_partner(
            email="inactive.venue@example.com",
            password="StrongPassword123!",
            full_name="Власник Неакт Заклад",
            venue_data={
                "name": "Закритий Ресторан",
                "category": self.cat_rest,
                "phone": "+380501112266",
                "address_text": "Київ",
                "latitude": Decimal("50.450100"),
                "longitude": Decimal("30.523400"),
            },
        )
        verify_user(self.p_inactive_venue, actor=self.admin)
        Venue.objects.filter(owner=self.p_inactive_venue).update(is_active=False)

        # Verified partner with deactivated owner — must NOT appear
        self.p_inactive_owner = register_partner(
            email="inactive.owner@example.com",
            password="StrongPassword123!",
            full_name="Деактивований Власник",
            venue_data={
                "name": "Заклад Деакт Власника",
                "category": self.cat_rest,
                "phone": "+380501112277",
                "address_text": "Київ",
                "latitude": Decimal("50.450100"),
                "longitude": Decimal("30.523400"),
            },
        )
        verify_user(self.p_inactive_owner, actor=self.admin)
        set_user_active(self.p_inactive_owner, is_active=False, actor=self.admin)

        # Verified partner in inactive category — must NOT appear
        self.p_inactive_cat = register_partner(
            email="inactive.cat@example.com",
            password="StrongPassword123!",
            full_name="Архівний Власник",
        )
        verify_user(self.p_inactive_cat, actor=self.admin)
        Venue.objects.create(
            owner=self.p_inactive_cat,
            category=self.cat_hidden,
            name="Архівний Заклад",
            phone="+380501112288",
            address_text="Київ",
            latitude=Decimal("50.450100"),
            longitude=Decimal("30.523400"),
        )

    def test_only_verified_active_venues_in_active_categories_are_visible(self):
        visible_names = set(visible_venues().values_list("name", flat=True))
        self.assertEqual(visible_names, {"Піца Майдан", "Аптека КПІ"})

        # Unverified venue detail returns 404 publicly
        resp = self.client.get(reverse("catalog:venue_detail", args=[self.p_unverified.venue.pk]))
        self.assertEqual(resp.status_code, 404)

    def test_distance_sorting_category_filter_and_search(self):
        moment = datetime(2026, 6, 1, 10, 0, tzinfo=dt_timezone.utc)  # 13:00 Kyiv

        # From Maidan -> Піца Майдан is closer than Аптека КПІ
        from_maidan = list_catalog_venues(
            client_lat=Decimal("50.450100"),
            client_lng=Decimal("30.523400"),
            now=moment,
        )
        self.assertEqual([i.venue.name for i in from_maidan], ["Піца Майдан", "Аптека КПІ"])
        self.assertLess(from_maidan[0].distance_km, from_maidan[1].distance_km)

        # From KPI -> Аптека КПІ is closer than Піца Майдан
        from_kpi = list_catalog_venues(
            client_lat=Decimal("50.449500"),
            client_lng=Decimal("30.461500"),
            now=moment,
        )
        self.assertEqual([i.venue.name for i in from_kpi], ["Аптека КПІ", "Піца Майдан"])

        # Category filter
        only_pharm = list_catalog_venues(category_slug="pharmacies", now=moment)
        self.assertEqual([i.venue.name for i in only_pharm], ["Аптека КПІ"])

        # Name search (case-insensitive)
        by_query = list_catalog_venues(query="піца", now=moment)
        self.assertEqual([i.venue.name for i in by_query], ["Піца Майдан"])

    def test_catalog_home_http_and_save_delivery_address(self):
        client_user = register_client(
            email="catalog.client@example.com",
            password="StrongPassword123!",
            full_name="Клієнт Каталогу",
        )
        self.client.force_login(client_user)

        # Missing coordinates rejected on save_delivery_address
        resp_bad = self.client.post(
            reverse("catalog:save_delivery_address"),
            data={"delivery_address_text": "Без координат"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp_bad.status_code, 400)

        # Valid coordinates saved to ClientProfile & used to sort catalog
        resp_ok = self.client.post(
            reverse("catalog:save_delivery_address"),
            data={
                "delivery_address_text": "КПІ, корпус 1",
                "delivery_lat": "50.449500",
                "delivery_lng": "30.461500",
            },
        )
        self.assertRedirects(resp_ok, reverse("catalog:home"))

        resp_home = self.client.get(reverse("catalog:home"))
        self.assertEqual(resp_home.status_code, 200)
        body = resp_home.content.decode()
        self.assertLess(body.index("Аптека КПІ"), body.index("Піца Майдан"))
        self.assertNotIn("Секретна Піца", body)
        # Catalog cards display rating badge (or "Новий" when unrated)
        self.assertIn("sd-rating-pill", body)
        self.assertIn("Новий", body)


class PartnerRegistrationAndMenuManagementTests(TestCase):
    def setUp(self):
        self.temp_media = tempfile.mkdtemp()
        self.admin = User.objects.create_superuser(
            email="menu.admin@example.com",
            password="StrongPassword123!",
            full_name="Адмін Меню",
        )
        self.category = VenueCategory.objects.create(
            name="Ресторани", slug="restaurants", sort_order=1, is_active=True
        )
        self.partner_a = register_partner(
            email="partner.a@example.com",
            password="StrongPassword123!",
            full_name="Партнер А",
            venue_data={
                "name": "Заклад А",
                "category": self.category,
                "phone": "+380671112233",
                "address_text": "вул. Саксаганського, 1",
                "latitude": Decimal("50.439000"),
                "longitude": Decimal("30.510000"),
            },
        )
        self.partner_b = register_partner(
            email="partner.b@example.com",
            password="StrongPassword123!",
            full_name="Партнер Б",
            venue_data={
                "name": "Заклад Б",
                "category": self.category,
                "phone": "+380671112244",
                "address_text": "вул. Володимирська, 10",
                "latitude": Decimal("50.452000"),
                "longitude": Decimal("30.515000"),
            },
        )
        verify_user(self.partner_a, actor=self.admin)
        verify_user(self.partner_b, actor=self.admin)

    def tearDown(self):
        shutil.rmtree(self.temp_media, ignore_errors=True)

    def test_partner_http_registration_creates_venue_and_default_hours(self):
        with override_settings(MEDIA_ROOT=self.temp_media):
            # Missing coordinates when active categories exist -> rejected
            resp_no_coords = self.client.post(
                reverse("accounts:register"),
                data={
                    "role": UserRole.PARTNER,
                    "email": "new.partner@example.com",
                    "full_name": "Новий Партнер",
                    "password1": "ValidPass123!",
                    "password2": "ValidPass123!",
                    "accept_terms": "on",
                    "venue_name": "Бургерна",
                    "venue_category": str(self.category.pk),
                    "venue_phone": "+380501234567",
                    "venue_address_text": "м. Київ, вул. Шота Руставелі, 5",
                },
            )
            self.assertEqual(resp_no_coords.status_code, 200)
            self.assertFalse(User.objects.filter(email="new.partner@example.com").exists())

            # Full valid partner + venue registration
            resp_ok = self.client.post(
                reverse("accounts:register"),
                data={
                    "role": UserRole.PARTNER,
                    "email": "new.partner@example.com",
                    "full_name": "Новий Партнер",
                    "password1": "ValidPass123!",
                    "password2": "ValidPass123!",
                    "accept_terms": "on",
                    "venue_name": "Бургерна",
                    "venue_category": str(self.category.pk),
                    "venue_description": "Смачні бургери",
                    "venue_phone": "+380501234567",
                    "venue_logo": _make_png(),
                    "venue_address_text": "м. Київ, вул. Шота Руставелі, 5",
                    "venue_latitude": "50.438500",
                    "venue_longitude": "30.521000",
                },
            )
            self.assertRedirects(resp_ok, reverse("accounts:pending_verification"))

            user = User.objects.get(email="new.partner@example.com")
            self.assertFalse(user.is_verified)
            venue = Venue.objects.get(owner=user)
            self.assertEqual(venue.name, "Бургерна")
            self.assertEqual(WorkingHours.objects.filter(venue=venue).count(), 7)
            self.assertFalse(visible_venues().filter(pk=venue.pk).exists())

            # After admin verification -> becomes visible in catalog
            verify_user(user, actor=self.admin)
            self.assertTrue(visible_venues().filter(pk=venue.pk).exists())

    def test_partner_menu_crud_stoplist_and_cross_venue_403_isolation(self):
        self.client.force_login(self.partner_a)

        # Create section, item, modifier group, modifier via HTTP
        self.assertRedirects(
            self.client.post(
                reverse("catalog:partner_section_create"),
                data={"name": "Піца", "sort_order": "1"},
            ),
            reverse("catalog:partner_menu"),
        )
        section = MenuSection.objects.get(venue=self.partner_a.venue, name="Піца")

        self.assertRedirects(
            self.client.post(
                reverse("catalog:partner_item_create"),
                data={
                    "section": str(section.pk),
                    "name": "Пепероні",
                    "description": "Гостра піца",
                    "price": "249.50",
                    "is_available": "on",
                    "sort_order": "1",
                },
            ),
            reverse("catalog:partner_menu"),
        )
        item = MenuItem.objects.get(section=section, name="Пепероні")
        self.assertEqual(item.price, Decimal("249.50"))
        self.assertTrue(item.is_available)

        self.assertRedirects(
            self.client.post(
                reverse("catalog:partner_modgroup_create", args=[item.pk]),
                data={
                    "name": "Розмір",
                    "selection_type": ModifierSelectionType.SINGLE,
                    "is_required": "on",
                    "sort_order": "1",
                },
            ),
            reverse("catalog:partner_menu"),
        )
        group = ModifierGroup.objects.get(menu_item=item, name="Розмір")

        self.assertRedirects(
            self.client.post(
                reverse("catalog:partner_modifier_create", args=[group.pk]),
                data={
                    "name": "Велика 40 см",
                    "price_delta": "65.00",
                    "is_available": "on",
                    "sort_order": "1",
                },
            ),
            reverse("catalog:partner_menu"),
        )
        modifier = Modifier.objects.get(group=group, name="Велика 40 см")

        # Instant stop-list toggle via AJAX JSON for item & modifier
        resp_item_toggle = self.client.post(
            reverse("catalog:partner_item_toggle_availability", args=[item.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp_item_toggle.status_code, 200)
        self.assertFalse(resp_item_toggle.json()["data"]["is_available"])
        item.refresh_from_db()
        self.assertFalse(item.is_available)

        resp_mod_toggle = self.client.post(
            reverse("catalog:partner_modifier_toggle_availability", args=[modifier.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp_mod_toggle.status_code, 200)
        self.assertFalse(resp_mod_toggle.json()["data"]["is_available"])
        modifier.refresh_from_db()
        self.assertFalse(modifier.is_available)

        # Public venue_detail displays menu, modifiers, and stop-list badges
        resp_detail = self.client.get(
            reverse("catalog:venue_detail", args=[self.partner_a.venue.pk])
        )
        self.assertEqual(resp_detail.status_code, 200)
        self.assertContains(resp_detail, "Пепероні")
        self.assertContains(resp_detail, "Велика 40 см")
        self.assertContains(resp_detail, "стоп-лист")

        # Cross-partner isolation: Partner B gets 403 on all Partner A menu endpoints
        self.client.force_login(self.partner_b)
        forbidden_urls = [
            reverse("catalog:partner_section_edit", args=[section.pk]),
            reverse("catalog:partner_section_delete", args=[section.pk]),
            reverse("catalog:partner_item_edit", args=[item.pk]),
            reverse("catalog:partner_item_delete", args=[item.pk]),
            reverse("catalog:partner_item_toggle_availability", args=[item.pk]),
            reverse("catalog:partner_modgroup_create", args=[item.pk]),
            reverse("catalog:partner_modgroup_edit", args=[group.pk]),
            reverse("catalog:partner_modgroup_delete", args=[group.pk]),
            reverse("catalog:partner_modifier_create", args=[group.pk]),
            reverse("catalog:partner_modifier_edit", args=[modifier.pk]),
            reverse("catalog:partner_modifier_delete", args=[modifier.pk]),
            reverse("catalog:partner_modifier_toggle_availability", args=[modifier.pk]),
        ]
        for url in forbidden_urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.post(url).status_code, 403)

        # Also verify service layer rejects cross-partner mutation
        with self.assertRaises(DomainError) as ctx:
            create_menu_section(self.partner_a.venue, actor=self.partner_b, name="Чужий")
        self.assertEqual(ctx.exception.http_status, 403)

        # Service layer cleanly converts non-numeric string prices to ValidationFailed (400)
        self.partner_a.refresh_from_db()
        with self.assertRaises(DomainError) as bad_price_ctx:
            create_menu_item(
                section,
                actor=self.partner_a,
                name="Некоректна ціна",
                price="not-a-number",
            )
        self.assertEqual(bad_price_ctx.exception.http_status, 400)

    def test_partner_schedule_and_manual_pause_views(self):
        self.client.force_login(self.partner_a)

        post_data = {}
        for day in Weekday.values:
            post_data[f"day_{day}-weekday"] = str(day)
            if day == Weekday.MONDAY:
                post_data[f"day_{day}-mode"] = WorkingHoursMode.HOURS
                post_data[f"day_{day}-opens_at"] = "18:00"
                post_data[f"day_{day}-closes_at"] = "02:00"
            elif day == Weekday.TUESDAY:
                post_data[f"day_{day}-mode"] = WorkingHoursMode.CLOSED
            else:
                post_data[f"day_{day}-mode"] = WorkingHoursMode.ALL_DAY

        resp = self.client.post(reverse("catalog:partner_schedule"), data=post_data)
        self.assertRedirects(resp, reverse("catalog:partner_schedule"))

        mon = WorkingHours.objects.get(venue=self.partner_a.venue, weekday=Weekday.MONDAY)
        tue = WorkingHours.objects.get(venue=self.partner_a.venue, weekday=Weekday.TUESDAY)
        wed = WorkingHours.objects.get(venue=self.partner_a.venue, weekday=Weekday.WEDNESDAY)
        self.assertEqual((mon.mode, mon.opens_at, mon.closes_at), ("hours", time(18, 0), time(2, 0)))
        self.assertEqual((tue.mode, tue.opens_at, tue.closes_at), ("closed", None, None))
        self.assertEqual((wed.mode, wed.opens_at, wed.closes_at), ("all_day", None, None))

        # Manual pause toggle
        resp_pause = self.client.post(
            reverse("catalog:partner_toggle_accepting"),
            data={"is_accepting_orders": "false"},
        )
        self.assertRedirects(resp_pause, reverse("catalog:partner_schedule"))
        self.partner_a.venue.refresh_from_db()
        self.assertFalse(self.partner_a.venue.is_accepting_orders)
