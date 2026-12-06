"""Wave 3 tests: maps (А7/А8), reorder (Б1), active banner (Б2), smart sort & fee preview (Б4/Г4),
password change & partner account (Б5), quick pause (Б6), guest cart merge (Г1),
histories & pagination (Г7), and role-aware navbar (Г8).
"""

from __future__ import annotations

import json
from datetime import time
from decimal import Decimal

from django.test import Client, TestCase
from django.urls import reverse

from accounts.models import CourierTransportType, User
from accounts.services import (
    register_client,
    register_courier,
    register_partner,
    verify_user,
)
from catalog.models import MenuItem, MenuSection, Venue, VenueCategory, Weekday, WorkingHoursMode
from catalog.selectors import get_partner_visibility_checklist, list_catalog_venues
from catalog.services import (
    create_menu_item,
    create_menu_section,
    toggle_item_availability,
    update_working_hours,
)
from courier.services import accept_order, deliver_order, pickup_order, set_courier_online_status
from orders.cart_services import add_to_cart, get_or_create_cart
from orders.checkout_services import create_order_from_cart, prepare_checkout
from orders.constants import OrderStatus, PaymentMethod
from orders.models import Order
from orders.services import confirm_order, mark_order_ready


class Wave3UXAndGuestCartTests(TestCase):
    def setUp(self) -> None:
        self.admin = User.objects.create_superuser(
            email="w3admin@example.com",
            password="Password123!",
            full_name="Адмін W3",
            phone="+380671110000",
        )
        self.category = VenueCategory.objects.create(
            name="Ресторани W3",
            slug="restaurants-w3",
            sort_order=1,
            is_active=True,
        )
        self.client_user = register_client(
            email="w3client@example.com",
            password="Password123!",
            full_name="Клієнт W3",
            phone="+380671110001",
        )
        self.partner = register_partner(
            email="w3partner@example.com",
            password="Password123!",
            full_name="Партнер W3",
            phone="+380671110002",
            venue_data={
                "name": "Піцерія Центр",
                "category": self.category,
                "phone": "+380671110003",
                "address_text": "Хрещатик 10",
                "latitude": Decimal("50.450100"),
                "longitude": Decimal("30.523400"),
            },
        )
        verify_user(self.partner, actor=self.admin)
        self.partner.refresh_from_db()
        self.venue = Venue.objects.get(owner=self.partner)
        update_working_hours(
            self.venue,
            actor=self.admin,
            schedule_entries=[
                {"weekday": day, "mode": WorkingHoursMode.ALL_DAY, "opens_at": None, "closes_at": None}
                for day in Weekday.values
            ],
        )
        self.section = create_menu_section(self.venue, actor=self.partner, name="Основне")
        self.pizza = create_menu_item(
            self.section,
            actor=self.partner,
            name="Маргарита W3",
            price=Decimal("220.00"),
        )
        self.drink = create_menu_item(
            self.section,
            actor=self.partner,
            name="Кола W3",
            price=Decimal("50.00"),
        )

        self.courier_user = register_courier(
            email="w3courier@example.com",
            password="Password123!",
            full_name="Кур'єр W3",
            phone="+380671110004",
            transport_type=CourierTransportType.BICYCLE,
        )
        verify_user(self.courier_user, actor=self.admin)
        self.courier_user.refresh_from_db()
        self.courier = self.courier_user.courier_profile

    def _make_delivered_order(self) -> Order:
        add_to_cart(self.client_user, menu_item_id=self.pizza.pk, quantity=1)
        add_to_cart(self.client_user, menu_item_id=self.drink.pk, quantity=2)
        import uuid

        order, _ = create_order_from_cart(
            self.client_user,
            checkout_token=uuid.uuid4(),
            payment_method=PaymentMethod.CARD,
            address_lat=Decimal("50.451000"),
            address_lng=Decimal("30.524000"),
            address_text="Хрещатик 15",
            contact_phone="+380671110001",
            session=None,
        )
        confirm_order(order.pk, self.partner, estimated_prep_minutes=20)
        mark_order_ready(order.pk, self.partner)
        set_courier_online_status(self.courier_user, is_online=True)
        accept_order(order.pk, self.courier_user)
        pickup_order(order.pk, self.courier_user)
        order.refresh_from_db()
        deliver_order(order.pk, self.courier_user, delivery_pin=order.delivery_pin, require_pin=True)
        order.refresh_from_db()
        return order

    def test_guest_cart_add_update_and_auto_merge_on_client_login(self) -> None:
        """Г1: Anonymous guest builds session cart, sees /cart/, and merges seamlessly on login."""
        anon = Client()
        # Venue detail exposes modifier modal & add-to-cart for anonymous visitor
        v_resp = anon.get(reverse("catalog:venue_detail", args=[self.venue.pk]))
        self.assertEqual(v_resp.status_code, 200)
        self.assertContains(v_resp, "sdModifierModal")
        self.assertContains(v_resp, "js-add-to-cart")

        # Add item as anonymous guest via AJAX JSON
        add_resp = anon.post(
            reverse("orders:cart_add"),
            data=json.dumps({"menu_item_id": self.pizza.pk, "quantity": 2}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(add_resp.status_code, 200)
        payload = add_resp.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["data"]["cart_items_count"], 2)
        line_id = payload["data"]["cart_item_id"]

        # View guest cart
        cart_resp = anon.get(reverse("orders:cart"))
        self.assertEqual(cart_resp.status_code, 200)
        self.assertContains(cart_resp, "Маргарита W3")
        self.assertContains(cart_resp, "Увійти та оформити замовлення")

        # Update quantity in guest cart
        upd_resp = anon.post(
            reverse("orders:cart_item_update", args=[line_id]),
            data={"quantity": "3"},
        )
        self.assertEqual(upd_resp.status_code, 302)

        # Log in as client -> guest cart merges automatically into DB Cart
        login_resp = anon.post(
            reverse("accounts:login"),
            data={"email": self.client_user.email, "password": "Password123!"},
        )
        self.assertEqual(login_resp.status_code, 302)
        db_cart = get_or_create_cart(self.client_user)
        self.assertEqual(db_cart.venue_id, self.venue.pk)
        self.assertEqual(db_cart.items.get().quantity, 3)

        # Authenticated partner/courier still receive 403 on cart endpoints
        p_http = Client()
        p_http.force_login(self.partner)
        self.assertEqual(p_http.get(reverse("orders:cart")).status_code, 403)
        self.assertEqual(
            p_http.post(
                reverse("orders:cart_add"),
                data=json.dumps({"menu_item_id": self.pizza.pk, "quantity": 1}),
                content_type="application/json",
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            ).status_code,
            403,
        )

    def test_reorder_skips_stoplist_items_gracefully(self) -> None:
        """Б1: 1-click reorder copies available items and skips stop-list items."""
        order = self._make_delivered_order()
        # Put drink into stop-list before reordering
        toggle_item_availability(self.drink, actor=self.partner, is_available=False)

        c_http = Client()
        c_http.force_login(self.client_user)
        resp = c_http.post(reverse("orders:reorder", args=[order.pk]), follow=True)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Кола W3")
        self.assertContains(resp, "Маргарита W3")

        cart = get_or_create_cart(self.client_user)
        self.assertEqual(cart.items.count(), 1)
        self.assertEqual(cart.items.first().menu_item_id, self.pizza.pk)

    def test_catalog_markers_smart_sorting_and_empty_venue_badge(self) -> None:
        """А8 + Б4 + Г4: Catalog renders venue markers, sorts open+non-empty first, badges empty."""
        empty_partner = register_partner(
            email="empty_partner@example.com",
            password="Password123!",
            full_name="Порожній Партнер",
            phone="+380671110099",
            venue_data={
                "name": "ААА Порожній Заклад",
                "category": self.category,
                "phone": "+380671110098",
                "address_text": "Хрещатик 1",
                "latitude": Decimal("50.450100"),
                "longitude": Decimal("30.523400"),
            },
        )
        verify_user(empty_partner, actor=self.admin)
        empty_partner.refresh_from_db()
        empty_venue = Venue.objects.get(owner=empty_partner)
        update_working_hours(
            empty_venue,
            actor=self.admin,
            schedule_entries=[
                {"weekday": day, "mode": WorkingHoursMode.ALL_DAY, "opens_at": None, "closes_at": None}
                for day in Weekday.values
            ],
        )

        # Smart sorting puts Піцерія Центр (has items) before ААА Порожній Заклад (0 items)
        ranked = list_catalog_venues(
            client_lat=Decimal("50.450100"),
            client_lng=Decimal("30.523400"),
        )
        self.assertEqual(ranked[0].venue.pk, self.venue.pk)
        self.assertTrue(ranked[0].has_available_items)
        self.assertFalse(ranked[1].has_available_items)

        # Partner visibility checklist flags empty venue
        checklist = get_partner_visibility_checklist(empty_venue, empty_partner)
        self.assertFalse(checklist["can_receive_orders"])
        self.assertEqual(checklist["available_items_count"], 0)

        # Home page renders markers JSON and empty badge
        resp = Client().get(reverse("catalog:home"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "sdCatalogVenueMarkers")
        self.assertContains(resp, "Меню наповнюється")

    def test_client_profile_leaflet_map_and_password_change_and_partner_account(self) -> None:
        """А7 + Б5: Client profile has Leaflet map & structured address; password change & partner account work."""
        c_http = Client()
        c_http.force_login(self.client_user)
        prof_resp = c_http.get(reverse("accounts:client_profile"))
        self.assertEqual(prof_resp.status_code, 200)
        self.assertContains(prof_resp, "sd-map-picker")
        self.assertContains(prof_resp, "delivery_entrance")
        self.assertContains(prof_resp, reverse("accounts:password_change"))

        # Change client password
        pw_resp = c_http.post(
            reverse("accounts:password_change"),
            data={
                "old_password": "Password123!",
                "new_password1": "NewSecretPass99!",
                "new_password2": "NewSecretPass99!",
            },
        )
        self.assertEqual(pw_resp.status_code, 302)
        self.client_user.refresh_from_db()
        self.assertTrue(self.client_user.check_password("NewSecretPass99!"))

        # Partner updates personal User profile
        p_http = Client()
        p_http.force_login(self.partner)
        upd_resp = p_http.post(
            reverse("accounts:partner_account_profile"),
            data={"full_name": "Оновлений Власник", "phone": "+380991234567"},
        )
        self.assertEqual(upd_resp.status_code, 302)
        self.partner.refresh_from_db()
        self.assertEqual(self.partner.full_name, "Оновлений Власник")
        self.assertEqual(self.partner.phone, "+380991234567")

    def test_partner_quick_pause_and_histories_and_active_banner(self) -> None:
        """Б2 + Б6 + Г7 + Г8: Quick pause on dashboard, courier/partner histories, and active order banner."""
        order = self._make_delivered_order()

        # Partner quick pause from dashboard redirects right back to dashboard
        p_http = Client()
        p_http.force_login(self.partner)
        pause_resp = p_http.post(
            reverse("catalog:partner_toggle_accepting"),
            data={"is_accepting_orders": "0", "next": reverse("orders:partner_dashboard")},
        )
        self.assertRedirects(pause_resp, reverse("orders:partner_dashboard"))
        self.venue.refresh_from_db()
        self.assertFalse(self.venue.is_accepting_orders)

        # Resume accepting so partner archive & future orders work
        p_http.post(
            reverse("catalog:partner_toggle_accepting"),
            data={"is_accepting_orders": "1", "next": reverse("orders:partner_dashboard")},
        )

        # Partner archive with search
        arch_resp = p_http.get(
            reverse("orders:partner_history") + f"?q={order.pk}&status={OrderStatus.DELIVERED}"
        )
        self.assertEqual(arch_resp.status_code, 200)
        self.assertContains(arch_resp, f"№{order.pk}")
        self.assertContains(arch_resp, "Маргарита W3")

        # Courier history shows completed delivery
        cr_http = Client()
        cr_http.force_login(self.courier_user)
        ch_resp = cr_http.get(reverse("courier:history"))
        self.assertEqual(ch_resp.status_code, 200)
        self.assertContains(ch_resp, f"№{order.pk}")
        self.assertContains(ch_resp, self.venue.name)

        # Create a new active order -> client sees active-order banner on catalog home (Б2)
        import uuid

        add_to_cart(self.client_user, menu_item_id=self.pizza.pk, quantity=1)
        active_order, _ = create_order_from_cart(
            self.client_user,
            checkout_token=uuid.uuid4(),
            payment_method=PaymentMethod.CASH,
            address_lat=Decimal("50.451000"),
            address_lng=Decimal("30.524000"),
            address_text="Хрещатик 15",
            contact_phone="+380671110001",
            session=None,
        )
        c_http = Client()
        c_http.force_login(self.client_user)
        home_resp = c_http.get(reverse("catalog:home"))
        self.assertEqual(home_resp.status_code, 200)
        self.assertContains(home_resp, f"Активне замовлення №{active_order.pk}")
