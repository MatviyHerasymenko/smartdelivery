"""End-to-end HTTP integration tests covering Stages 1–3 via Django Client.

Verifies real HTTP flows with template rendering, CSRF enforcement, RBAC,
catalog & partner menu management, server-side cart persistence/merging/conflicts,
checkout price/stop-list drift protection, idempotency, and snapshot immutability.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from decimal import Decimal

from django.test import Client, TestCase
from django.urls import reverse

from accounts.models import CourierTransportType, User, UserRole
from accounts.services import verify_user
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
from core.models import PlatformSettings
from orders.constants import OrderStatus, PaymentMethod, PaymentStatus
from orders.models import Cart, CartItem, Order


def _extract_html_ids(html: str) -> Counter[str]:
    return Counter(re.findall(r'\bid="([^"]+)"', html))


def _set_all_day_schedule_post_data() -> dict[str, str]:
    data: dict[str, str] = {}
    for day in Weekday.values:
        data[f"day_{day}-weekday"] = str(day)
        data[f"day_{day}-mode"] = WorkingHoursMode.ALL_DAY
    return data


class Stages1To3EndToEndHttpTests(TestCase):
    """Full HTTP click-through coverage for Stages 1–3 on PostgreSQL."""

    def setUp(self) -> None:
        settings_obj = PlatformSettings.load()
        settings_obj.commission_percent = Decimal("15.00")
        settings_obj.delivery_base_fee = Decimal("40.00")
        settings_obj.delivery_fee_per_km = Decimal("10.00")
        settings_obj.max_delivery_distance_km = Decimal("15.00")
        settings_obj.save()

        self.admin = User.objects.create_superuser(
            email="e2e.admin@example.com",
            password="AdminPassword123!",
            full_name="Адміністратор E2E",
        )
        self.cat_pizza = VenueCategory.objects.create(
            name="Піцерії", slug="e2e-pizza", sort_order=1, is_active=True
        )
        self.cat_burgers = VenueCategory.objects.create(
            name="Бургери", slug="e2e-burgers", sort_order=2, is_active=True
        )

    def _register_partner_with_venue_http(
        self,
        http: Client,
        *,
        email: str,
        venue_name: str,
        category: VenueCategory,
        lat: str,
        lng: str,
    ) -> tuple[User, Venue]:
        resp = http.post(
            reverse("accounts:register"),
            data={
                "role": UserRole.PARTNER,
                "email": email,
                "full_name": f"Власник {venue_name}",
                "phone": "+380671234567",
                "password1": "PartnerPass123!",
                "password2": "PartnerPass123!",
                "accept_terms": "on",
                "venue_name": venue_name,
                "venue_category": str(category.pk),
                "venue_description": f"Опис {venue_name}",
                "venue_phone": "+380671234567",
                "venue_address_text": "м. Київ, вул. Хрещатик, 1",
                "venue_latitude": lat,
                "venue_longitude": lng,
            },
        )
        self.assertRedirects(resp, reverse("accounts:pending_verification"))
        user = User.objects.get(email=email.lower())
        venue = Venue.objects.get(owner=user)
        return user, venue

    def _verify_user_via_admin_http(self, target_user: User) -> None:
        admin_http = Client()
        admin_http.force_login(self.admin)
        resp = admin_http.post(
            reverse("admin:accounts_user_changelist"),
            data={
                "action": "action_verify_users",
                "_selected_action": [str(target_user.pk)],
            },
        )
        self.assertEqual(resp.status_code, 302)
        target_user.refresh_from_db()
        self.assertTrue(target_user.is_verified)

    # ------------------------------------------------------------------
    # Scenario (a): Registration -> Verification Gate -> RBAC across apps
    # ------------------------------------------------------------------

    def test_scenario_a_registration_verification_and_cross_app_rbac(self) -> None:
        client_http = Client()
        partner_http = Client()
        courier_http = Client()

        # 1. Register client via HTTP
        resp_c = client_http.post(
            reverse("accounts:register"),
            data={
                "role": UserRole.CLIENT,
                "email": "e2e.client@example.com",
                "full_name": "Ірина Клієнт",
                "phone": "+380501234567",
                "password1": "ClientPass123!",
                "password2": "ClientPass123!",
                "accept_terms": "on",
            },
        )
        self.assertRedirects(resp_c, reverse("home"))
        self.assertEqual(client_http.get(reverse("catalog:home")).status_code, 200)
        self.assertEqual(client_http.get(reverse("orders:cart")).status_code, 200)
        self.assertEqual(client_http.get(reverse("orders:history")).status_code, 200)
        self.assertEqual(client_http.get(reverse("accounts:client_profile")).status_code, 200)

        # 2. Register partner & courier via HTTP (both start unverified)
        partner, venue = self._register_partner_with_venue_http(
            partner_http,
            email="e2e.partner@example.com",
            venue_name="Неаполь E2E",
            category=self.cat_pizza,
            lat="50.450100",
            lng="30.523400",
        )
        resp_k = courier_http.post(
            reverse("accounts:register"),
            data={
                "role": UserRole.COURIER,
                "email": "e2e.courier@example.com",
                "full_name": "Дмитро Кур'єр",
                "phone": "+380931234567",
                "transport_type": CourierTransportType.BICYCLE,
                "password1": "CourierPass123!",
                "password2": "CourierPass123!",
                "accept_terms": "on",
            },
        )
        self.assertRedirects(resp_k, reverse("accounts:pending_verification"))
        courier = User.objects.get(email="e2e.courier@example.com")

        # 3. Unverified partner blocked on all partner workspace URLs & hidden from catalog
        for url_name in (
            "catalog:partner_menu",
            "catalog:partner_schedule",
            "catalog:partner_profile",
        ):
            self.assertRedirects(
                partner_http.get(reverse(url_name)),
                reverse("accounts:pending_verification"),
            )
        self.assertEqual(
            client_http.get(reverse("catalog:venue_detail", args=[venue.pk])).status_code,
            404,
        )

        # Unverified courier blocked on courier workspace URLs
        self.assertRedirects(
            courier_http.get(reverse("accounts:courier_dashboard_stub")),
            reverse("accounts:pending_verification"),
        )
        self.assertRedirects(
            courier_http.get(reverse("accounts:courier_profile")),
            reverse("accounts:pending_verification"),
        )

        # 4. Verify partner via Admin custom action & courier via service
        self._verify_user_via_admin_http(partner)
        verify_user(courier, actor=self.admin)

        # Partner & courier workspaces open with HTTP 200
        self.assertEqual(partner_http.get(reverse("catalog:partner_menu")).status_code, 200)
        self.assertEqual(partner_http.get(reverse("catalog:partner_schedule")).status_code, 200)
        self.assertEqual(partner_http.get(reverse("catalog:partner_profile")).status_code, 200)
        self.assertEqual(courier_http.get(reverse("accounts:courier_profile")).status_code, 200)

        # 5. Cross-role RBAC returns 403 on all foreign routes (HTML & AJAX JSON)
        for url in (
            reverse("catalog:partner_menu"),
            reverse("catalog:partner_schedule"),
            reverse("catalog:partner_profile"),
            reverse("accounts:courier_profile"),
        ):
            self.assertEqual(client_http.get(url).status_code, 403)

        for actor_http in (partner_http, courier_http):
            for client_url in (
                reverse("orders:cart"),
                reverse("orders:checkout"),
                reverse("orders:history"),
                reverse("accounts:client_profile"),
            ):
                self.assertEqual(actor_http.get(client_url).status_code, 403)
            ajax_add = actor_http.post(
                reverse("orders:cart_add"),
                data=json.dumps({"menu_item_id": 1, "quantity": 1}),
                content_type="application/json",
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )
            self.assertEqual(ajax_add.status_code, 403)
            self.assertEqual(ajax_add.json()["error"]["code"], "forbidden")

        self.assertEqual(courier_http.get(reverse("catalog:partner_menu")).status_code, 403)
        self.assertEqual(partner_http.get(reverse("accounts:courier_profile")).status_code, 403)

    # ------------------------------------------------------------------
    # Scenario (b)–(e): Full E2E HTTP lifecycle across catalog, cart & checkout
    # ------------------------------------------------------------------

    def test_scenarios_b_c_d_e_full_http_journey_with_csrf_and_snapshots(self) -> None:
        # Prepare two verified partners via HTTP registration + admin verification
        p1_http = Client()
        partner1, venue1 = self._register_partner_with_venue_http(
            p1_http,
            email="journey.p1@example.com",
            venue_name="Піца Центр",
            category=self.cat_pizza,
            lat="50.450100",
            lng="30.523400",
        )
        self._verify_user_via_admin_http(partner1)

        p2_http = Client()
        partner2, venue2 = self._register_partner_with_venue_http(
            p2_http,
            email="journey.p2@example.com",
            venue_name="Бургер КПІ",
            category=self.cat_burgers,
            lat="50.449600",
            lng="30.461700",
        )
        self._verify_user_via_admin_http(partner2)

        # Scenario (b): Set overnight shift via HTTP on venue1, then 24/7 for deterministic checkout
        overnight_data = _set_all_day_schedule_post_data()
        overnight_data[f"day_{Weekday.MONDAY}-mode"] = WorkingHoursMode.HOURS
        overnight_data[f"day_{Weekday.MONDAY}-opens_at"] = "18:00"
        overnight_data[f"day_{Weekday.MONDAY}-closes_at"] = "02:00"
        overnight_data[f"day_{Weekday.TUESDAY}-mode"] = WorkingHoursMode.CLOSED
        resp_sched = p1_http.post(reverse("catalog:partner_schedule"), data=overnight_data)
        self.assertRedirects(resp_sched, reverse("catalog:partner_schedule"))
        mon = WorkingHours.objects.get(venue=venue1, weekday=Weekday.MONDAY)
        self.assertEqual(mon.opens_at.strftime("%H:%M"), "18:00")
        self.assertEqual(mon.closes_at.strftime("%H:%M"), "02:00")

        # Set both venues to 24/7 via HTTP so checkout runs deterministically at any clock hour
        self.assertRedirects(
            p1_http.post(reverse("catalog:partner_schedule"), data=_set_all_day_schedule_post_data()),
            reverse("catalog:partner_schedule"),
        )
        self.assertRedirects(
            p2_http.post(reverse("catalog:partner_schedule"), data=_set_all_day_schedule_post_data()),
            reverse("catalog:partner_schedule"),
        )

        # Partner 1 builds menu with modifiers & a stop-listed item via HTTP
        p1_http.post(reverse("catalog:partner_section_create"), {"name": "Піца", "sort_order": "1"})
        sec1 = MenuSection.objects.get(venue=venue1, name="Піца")

        p1_http.post(
            reverse("catalog:partner_item_create"),
            {
                "section": str(sec1.pk),
                "name": "Кватро Формаджі",
                "description": "Чотири сири",
                "price": "200.00",
                "is_available": "on",
                "sort_order": "1",
            },
        )
        pizza = MenuItem.objects.get(section=sec1, name="Кватро Формаджі")

        p1_http.post(
            reverse("catalog:partner_item_create"),
            {
                "section": str(sec1.pk),
                "name": "Лимонад",
                "price": "50.00",
                "is_available": "on",
                "sort_order": "2",
            },
        )
        lemonade = MenuItem.objects.get(section=sec1, name="Лимонад")

        p1_http.post(
            reverse("catalog:partner_modgroup_create", args=[pizza.pk]),
            {
                "name": "Розмір",
                "selection_type": ModifierSelectionType.SINGLE,
                "is_required": "on",
                "sort_order": "1",
            },
        )
        size_grp = ModifierGroup.objects.get(menu_item=pizza, name="Розмір")
        p1_http.post(
            reverse("catalog:partner_modifier_create", args=[size_grp.pk]),
            {"name": "30 см", "price_delta": "0.00", "is_available": "on", "sort_order": "1"},
        )
        p1_http.post(
            reverse("catalog:partner_modifier_create", args=[size_grp.pk]),
            {"name": "40 см", "price_delta": "50.00", "is_available": "on", "sort_order": "2"},
        )
        size_30 = Modifier.objects.get(group=size_grp, name="30 см")
        size_40 = Modifier.objects.get(group=size_grp, name="40 см")

        p1_http.post(
            reverse("catalog:partner_modgroup_create", args=[pizza.pk]),
            {
                "name": "Добавки",
                "selection_type": ModifierSelectionType.MULTIPLE,
                "sort_order": "2",
            },
        )
        top_grp = ModifierGroup.objects.get(menu_item=pizza, name="Добавки")
        p1_http.post(
            reverse("catalog:partner_modifier_create", args=[top_grp.pk]),
            {"name": "Пармезан", "price_delta": "35.00", "is_available": "on", "sort_order": "1"},
        )
        p1_http.post(
            reverse("catalog:partner_modifier_create", args=[top_grp.pk]),
            {"name": "Рукола", "price_delta": "25.00", "is_available": "on", "sort_order": "2"},
        )
        parmesan = Modifier.objects.get(group=top_grp, name="Пармезан")
        rucola = Modifier.objects.get(group=top_grp, name="Рукола")

        # Partner 2 adds a burger item
        p2_http.post(reverse("catalog:partner_section_create"), {"name": "Бургери", "sort_order": "1"})
        sec2 = MenuSection.objects.get(venue=venue2, name="Бургери")
        p2_http.post(
            reverse("catalog:partner_item_create"),
            {
                "section": str(sec2.pk),
                "name": "Дабл Чізбургер",
                "price": "190.00",
                "is_available": "on",
                "sort_order": "1",
            },
        )
        burger = MenuItem.objects.get(section=sec2, name="Дабл Чізбургер")

        # Register client with CSRF checks enabled to verify real browser CSRF behavior!
        client_http = Client(enforce_csrf_checks=True)
        reg_get = client_http.get(reverse("accounts:register"))
        self.assertEqual(reg_get.status_code, 200)
        csrf = client_http.cookies["csrftoken"].value

        reg_post = client_http.post(
            reverse("accounts:register"),
            data={
                "csrfmiddlewaretoken": csrf,
                "role": UserRole.CLIENT,
                "email": "journey.client@example.com",
                "full_name": "Андрій Клієнт",
                "phone": "+380991112233",
                "password1": "ClientPass123!",
                "password2": "ClientPass123!",
                "accept_terms": "on",
            },
        )
        self.assertRedirects(reg_post, reverse("home"))
        csrf = client_http.cookies["csrftoken"].value

        # Client saves delivery address near KPI -> Бургер КПІ must appear before Піца Центр
        addr_post = client_http.post(
            reverse("catalog:save_delivery_address"),
            data={
                "csrfmiddlewaretoken": csrf,
                "delivery_address_text": "пр. Берестейський, 37",
                "delivery_lat": "50.449500",
                "delivery_lng": "30.461500",
            },
        )
        self.assertRedirects(addr_post, reverse("catalog:home"))
        home_resp = client_http.get(reverse("catalog:home"))
        self.assertEqual(home_resp.status_code, 200)
        home_html = home_resp.content.decode()
        self.assertLess(home_html.index("Бургер КПІ"), home_html.index("Піца Центр"))

        # Inspect venue1 menu page -> JSON data script for JS modal matches
        v1_resp = client_http.get(reverse("catalog:venue_detail", args=[venue1.pk]))
        self.assertEqual(v1_resp.status_code, 200)
        self.assertContains(v1_resp, 'id="sdMenuItemsData"')
        self.assertContains(v1_resp, 'id="sdModifierModal"')
        self.assertContains(v1_resp, 'id="sdVenueConflictModal"')
        csrf = client_http.cookies["csrftoken"].value

        # Scenario (c): Add dish twice with SAME modifiers in different order -> merges into qty=2
        add1 = client_http.post(
            reverse("orders:cart_add"),
            data=json.dumps(
                {
                    "menu_item_id": pizza.pk,
                    "modifier_ids": [rucola.pk, size_40.pk, parmesan.pk],
                    "quantity": 1,
                    "replace_venue": False,
                }
            ),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf,
        )
        self.assertEqual(add1.status_code, 200)
        self.assertEqual(add1.json()["data"]["cart_items_count"], 1)

        add2 = client_http.post(
            reverse("orders:cart_add"),
            data=json.dumps(
                {
                    "menu_item_id": pizza.pk,
                    "modifier_ids": [size_40.pk, parmesan.pk, rucola.pk],
                    "quantity": 1,
                    "replace_venue": False,
                }
            ),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf,
        )
        self.assertEqual(add2.status_code, 200)
        self.assertEqual(add2.json()["data"]["quantity"], 2)
        self.assertEqual(add2.json()["data"]["cart_items_count"], 2)

        # Add same dish with DIFFERENT modifier set -> separate row
        add3 = client_http.post(
            reverse("orders:cart_add"),
            data=json.dumps(
                {
                    "menu_item_id": pizza.pk,
                    "modifier_ids": [size_30.pk],
                    "quantity": 1,
                    "replace_venue": False,
                }
            ),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf,
        )
        self.assertEqual(add3.status_code, 200)
        self.assertEqual(add3.json()["data"]["cart_items_count"], 3)
        self.assertEqual(CartItem.objects.count(), 2)

        # Logout & login again -> DB cart survives intact
        client_http.post(reverse("accounts:logout"), data={"csrfmiddlewaretoken": csrf})
        login_get = client_http.get(reverse("accounts:login"))
        csrf = client_http.cookies["csrftoken"].value
        login_post = client_http.post(
            reverse("accounts:login"),
            data={
                "csrfmiddlewaretoken": csrf,
                "email": "journey.client@example.com",
                "password": "ClientPass123!",
            },
        )
        self.assertRedirects(login_post, reverse("catalog:home"))
        csrf = client_http.cookies["csrftoken"].value

        cart_resp = client_http.get(reverse("orders:cart"))
        self.assertEqual(cart_resp.status_code, 200)
        self.assertEqual(len(cart_resp.context["summary"].lines), 2)
        self.assertEqual(cart_resp.context["summary"].items_count, 3)

        # Conflict with Venue 2 -> 409 JSON; then replace_venue=True via HTTP -> swaps cleanly
        conflict = client_http.post(
            reverse("orders:cart_add"),
            data=json.dumps(
                {
                    "menu_item_id": burger.pk,
                    "modifier_ids": [],
                    "quantity": 1,
                    "replace_venue": False,
                }
            ),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf,
        )
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["error"]["code"], "cart_venue_conflict")

        replaced = client_http.post(
            reverse("orders:cart_add"),
            data=json.dumps(
                {
                    "menu_item_id": burger.pk,
                    "modifier_ids": [],
                    "quantity": 2,
                    "replace_venue": True,
                }
            ),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf,
        )
        self.assertEqual(replaced.status_code, 200)
        self.assertEqual(replaced.json()["data"]["venue_id"], venue2.pk)
        self.assertEqual(replaced.json()["data"]["cart_items_count"], 2)

        # Switch back to Venue 1 via HTTP cart clear + add pizza & lemonade
        clear_resp = client_http.post(
            reverse("orders:cart_clear"),
            data={"csrfmiddlewaretoken": csrf},
        )
        self.assertRedirects(clear_resp, reverse("orders:cart"))
        self.assertIsNone(Cart.objects.get(client__email="journey.client@example.com").venue_id)

        client_http.post(
            reverse("orders:cart_add"),
            data=json.dumps(
                {
                    "menu_item_id": pizza.pk,
                    "modifier_ids": [size_40.pk, parmesan.pk],
                    "quantity": 1,
                }
            ),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf,
        )
        client_http.post(
            reverse("orders:cart_add"),
            data=json.dumps(
                {
                    "menu_item_id": lemonade.pk,
                    "modifier_ids": [],
                    "quantity": 1,
                }
            ),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf,
        )

        # Scenario (d.1): GET checkout -> verify no duplicate HTML IDs -> partner changes price -> POST rejected
        co_get = client_http.get(reverse("orders:checkout"))
        self.assertEqual(co_get.status_code, 200)
        id_counts = _extract_html_ids(co_get.content.decode())
        duplicates = {el_id: cnt for el_id, cnt in id_counts.items() if cnt > 1}
        self.assertEqual(duplicates, {}, f"Duplicate HTML IDs on checkout page: {duplicates}")
        self.assertEqual(co_get.context["form"].initial["contact_phone"], "+380991112233")
        stale_token = str(co_get.context["form"].initial["checkout_token"])

        # Partner edits lemonade price via HTTP (50.00 -> 65.00)
        p1_http.post(
            reverse("catalog:partner_item_edit", args=[lemonade.pk]),
            {
                "section": str(sec1.pk),
                "name": "Лимонад",
                "price": "65.00",
                "is_available": "on",
                "sort_order": "2",
            },
        )

        # Client posts stale token -> rejected, re-renders with new token
        co_drift = client_http.post(
            reverse("orders:checkout"),
            data={
                "csrfmiddlewaretoken": csrf,
                "checkout_token": stale_token,
                "delivery_lat": "50.449500",
                "delivery_lng": "30.461500",
                "delivery_address_text": "пр. Берестейський, 37, кв. 5",
                "contact_phone": "+380991112233",
                "payment_method": PaymentMethod.CASH,
            },
        )
        self.assertEqual(co_drift.status_code, 200)
        self.assertEqual(Order.objects.count(), 0)
        self.assertContains(co_drift, "Підсумок замовлення оновлено")
        fresh_token = str(co_drift.context["form"].initial["checkout_token"])
        self.assertNotEqual(stale_token, fresh_token)

        # Scenario (d.2): Partner puts lemonade into stop-list via HTTP between GET and POST -> rejected
        toggle_resp = p1_http.post(
            reverse("catalog:partner_item_toggle_availability", args=[lemonade.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(toggle_resp.status_code, 200)
        self.assertFalse(toggle_resp.json()["data"]["is_available"])

        co_stoplist = client_http.post(
            reverse("orders:checkout"),
            data={
                "csrfmiddlewaretoken": csrf,
                "checkout_token": fresh_token,
                "delivery_lat": "50.449500",
                "delivery_lng": "30.461500",
                "delivery_address_text": "пр. Берестейський, 37, кв. 5",
                "contact_phone": "+380991112233",
                "payment_method": PaymentMethod.CASH,
            },
        )
        self.assertEqual(co_stoplist.status_code, 200)
        self.assertEqual(Order.objects.count(), 0)
        self.assertContains(co_stoplist, "стоп-лист")
        # Ensure stop-list error is rendered once (blocking_error), not duplicated via messages
        self.assertEqual(co_stoplist.content.decode().count("наразі недоступна (стоп-лист)"), 1)

        # Remove stop-listed lemonade via HTTP cart_item_remove
        lemonade_line = CartItem.objects.get(menu_item=lemonade)
        rm_resp = client_http.post(
            reverse("orders:cart_item_remove", args=[lemonade_line.pk]),
            data={"csrfmiddlewaretoken": csrf},
        )
        self.assertRedirects(rm_resp, reverse("orders:cart"))

        # Scenario (e.1): Successful CASH checkout + duplicate POST with same token (idempotency)
        co_get2 = client_http.get(reverse("orders:checkout"))
        self.assertEqual(co_get2.status_code, 200)
        cash_token = str(co_get2.context["form"].initial["checkout_token"])
        cash_payload = {
            "csrfmiddlewaretoken": csrf,
            "checkout_token": cash_token,
            "delivery_lat": "50.449500",
            "delivery_lng": "30.461500",
            "delivery_address_text": "пр. Берестейський, 37, кв. 5",
            "contact_phone": "+380991112233",
            "payment_method": PaymentMethod.CASH,
            "customer_comment": "Подзвонити біля під'їзду",
        }
        cash_post_1 = client_http.post(reverse("orders:checkout"), data=cash_payload)
        cash_post_2 = client_http.post(reverse("orders:checkout"), data=cash_payload)

        self.assertEqual(Order.objects.count(), 1)
        cash_order = Order.objects.get()
        self.assertEqual(cash_order.status, OrderStatus.PENDING_PARTNER)
        self.assertEqual(cash_order.payment_method, PaymentMethod.CASH)
        self.assertEqual(cash_order.payment_status, PaymentStatus.PENDING)
        self.assertEqual(cash_order.items_total, Decimal("285.00"))  # 200 + 50 + 35
        self.assertRedirects(cash_post_1, reverse("orders:detail", args=[cash_order.pk]))
        self.assertRedirects(cash_post_2, reverse("orders:detail", args=[cash_order.pk]))

        # Scenario (e.2): Successful CARD (demo) checkout
        client_http.post(
            reverse("orders:cart_add"),
            data=json.dumps({"menu_item_id": burger.pk, "modifier_ids": [], "quantity": 1}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf,
        )
        co_get3 = client_http.get(reverse("orders:checkout"))
        card_token = str(co_get3.context["form"].initial["checkout_token"])
        card_post = client_http.post(
            reverse("orders:checkout"),
            data={
                "csrfmiddlewaretoken": csrf,
                "checkout_token": card_token,
                "delivery_lat": "50.449500",
                "delivery_lng": "30.461500",
                "delivery_address_text": "пр. Берестейський, 37",
                "contact_phone": "+380991112233",
                "payment_method": PaymentMethod.CARD,
            },
        )
        self.assertEqual(Order.objects.count(), 2)
        card_order = Order.objects.exclude(pk=cash_order.pk).get()
        self.assertEqual(card_order.payment_method, PaymentMethod.CARD)
        self.assertEqual(card_order.payment_status, PaymentStatus.PAID)
        self.assertRedirects(card_post, reverse("orders:detail", args=[card_order.pk]))

        # Scenario (e.3): Partner edits & deletes menu item and modifier via HTTP -> snapshot intact!
        p1_http.post(
            reverse("catalog:partner_item_edit", args=[pizza.pk]),
            {
                "section": str(sec1.pk),
                "name": "Змінена Піца",
                "price": "999.00",
                "is_available": "on",
                "sort_order": "1",
            },
        )
        self.assertRedirects(
            p1_http.post(reverse("catalog:partner_modifier_delete", args=[parmesan.pk])),
            reverse("catalog:partner_menu"),
        )
        self.assertRedirects(
            p1_http.post(reverse("catalog:partner_item_delete", args=[pizza.pk])),
            reverse("catalog:partner_menu"),
        )
        self.assertFalse(MenuItem.objects.filter(pk=pizza.pk).exists())
        self.assertFalse(Modifier.objects.filter(pk=parmesan.pk).exists())

        # Client renders order detail & history with HTTP 200 and original snapshots preserved
        detail_resp = client_http.get(reverse("orders:detail", args=[cash_order.pk]))
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, "Кватро Формаджі")
        self.assertContains(detail_resp, "Пармезан")
        self.assertContains(detail_resp, "285,00 грн")
        self.assertNotContains(detail_resp, "Змінена Піца")
        self.assertNotContains(detail_resp, "999,00")

        history_resp = client_http.get(reverse("orders:history"))
        self.assertEqual(history_resp.status_code, 200)
        self.assertContains(history_resp, f"Замовлення №{cash_order.pk}")
        self.assertContains(history_resp, f"Замовлення №{card_order.pk}")
