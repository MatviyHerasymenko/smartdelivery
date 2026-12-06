"""PostgreSQL tests for Stage 3: server-side cart, pricing, checkout, snapshots, triggers, idempotency."""

from __future__ import annotations

import json
import threading
import uuid
from decimal import Decimal
from unittest.mock import patch

from django.db import IntegrityError, close_old_connections, connection, transaction
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import CourierProfile, CourierTransportType
from accounts.services import (
    register_client,
    register_courier,
    register_partner,
    update_client_delivery_address,
    verify_user,
)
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
from catalog.services import (
    create_menu_item,
    create_menu_section,
    create_modifier,
    create_modifier_group,
    create_venue_for_partner,
    set_accepting_orders,
    toggle_item_availability,
    toggle_modifier_availability,
    update_menu_item,
)
from core.exceptions import CartVenueConflict, ValidationFailed
from core.geo import haversine_km
from core.models import PlatformSettings
from orders.cart_services import (
    add_to_cart,
    clear_cart,
    get_or_create_cart,
    make_configuration_key,
    remove_cart_item,
    update_cart_item_quantity,
)
from orders.checkout_services import (
    OpenDebtError,
    QuoteChangedError,
    create_order_from_cart,
    prepare_checkout,
)
from orders.constants import (
    ActorRole,
    OrderStatus,
    PaymentMethod,
    PaymentStatus,
    ReasonCode,
    Transition,
)
from orders.models import (
    Cart,
    CartItem,
    Order,
    OrderItem,
    OrderItemModifier,
    OrderStatusTransition,
)
from orders.pricing import calculate_delivery_fee


def _set_venue_all_day(venue: Venue) -> None:
    """Make venue open 24/7 across all weekdays so tests are deterministic at any clock time."""
    WorkingHours.objects.filter(venue=venue).update(
        mode=WorkingHoursMode.ALL_DAY,
        opens_at=None,
        closes_at=None,
    )


def _set_venue_closed_all_week(venue: Venue) -> None:
    WorkingHours.objects.filter(venue=venue).update(
        mode=WorkingHoursMode.CLOSED,
        opens_at=None,
        closes_at=None,
    )


def _create_venue_fixture(
    *,
    email: str,
    venue_name: str,
    category: VenueCategory,
    lat: Decimal = Decimal("50.450100"),
    lng: Decimal = Decimal("30.523400"),
    commission_override: Decimal | None = None,
) -> tuple:
    partner = register_partner(
        email=email,
        password="StrongPassword123!",
        full_name=f"Власник {venue_name}",
        phone="+380671112233",
    )
    partner = verify_user(partner)
    venue = create_venue_for_partner(
        partner,
        {
            "name": venue_name,
            "category": category,
            "description": "Тестовий заклад",
            "phone": "+380671112233",
            "address_text": "Київ, Майдан Незалежності, 1",
            "latitude": lat,
            "longitude": lng,
        },
    )
    if commission_override is not None:
        venue.commission_percent_override = commission_override
        venue.save(update_fields=["commission_percent_override"])
    _set_venue_all_day(venue)
    return partner, venue


class CartAndCheckoutTestCase(TestCase):
    """Comprehensive tests for cart, modifiers, pricing, checkout, snapshots, and SQL triggers."""

    def setUp(self) -> None:
        self.settings_obj = PlatformSettings.load()
        self.settings_obj.commission_percent = Decimal("15.00")
        self.settings_obj.delivery_base_fee = Decimal("40.00")
        self.settings_obj.delivery_fee_per_km = Decimal("10.00")
        self.settings_obj.max_delivery_distance_km = Decimal("15.00")
        self.settings_obj.save()

        self.category = VenueCategory.objects.create(
            name="Піцерії",
            slug="pizzerias",
            sort_order=1,
            is_active=True,
        )

        # Venue 1 at Maidan (50.4501, 30.5234)
        self.partner1, self.venue1 = _create_venue_fixture(
            email="partner1@example.com",
            venue_name="Піца Київ",
            category=self.category,
        )
        self.section1 = create_menu_section(
            self.venue1, actor=self.partner1, name="Піца"
        )
        self.pizza = create_menu_item(
            self.section1,
            actor=self.partner1,
            name="Маргарита",
            price=Decimal("180.00"),
        )
        self.cola = create_menu_item(
            self.section1,
            actor=self.partner1,
            name="Кола",
            price=Decimal("45.00"),
        )
        # Required single group: Size
        self.size_group = create_modifier_group(
            self.pizza,
            actor=self.partner1,
            name="Розмір",
            selection_type=ModifierSelectionType.SINGLE,
            is_required=True,
            sort_order=1,
        )
        self.size_30 = create_modifier(
            self.size_group,
            actor=self.partner1,
            name="30 см",
            price_delta=Decimal("0.00"),
            sort_order=1,
        )
        self.size_40 = create_modifier(
            self.size_group,
            actor=self.partner1,
            name="40 см",
            price_delta=Decimal("40.00"),
            sort_order=2,
        )
        # Optional multiple group: Toppings
        self.toppings_group = create_modifier_group(
            self.pizza,
            actor=self.partner1,
            name="Добавки",
            selection_type=ModifierSelectionType.MULTIPLE,
            is_required=False,
            sort_order=2,
        )
        self.cheese = create_modifier(
            self.toppings_group,
            actor=self.partner1,
            name="Подвійний сир",
            price_delta=Decimal("30.00"),
            sort_order=1,
        )
        self.olives = create_modifier(
            self.toppings_group,
            actor=self.partner1,
            name="Оливки",
            price_delta=Decimal("20.00"),
            sort_order=2,
        )

        # Venue 2 for venue-conflict and separate-item modifier tests
        self.partner2, self.venue2 = _create_venue_fixture(
            email="partner2@example.com",
            venue_name="Бургер Дім",
            category=self.category,
            lat=Decimal("50.454700"),
            lng=Decimal("30.523800"),
        )
        self.section2 = create_menu_section(
            self.venue2, actor=self.partner2, name="Бургери"
        )
        self.burger = create_menu_item(
            self.section2,
            actor=self.partner2,
            name="Чізбургер",
            price=Decimal("150.00"),
        )
        self.burger_group = create_modifier_group(
            self.burger,
            actor=self.partner2,
            name="Соус",
            selection_type=ModifierSelectionType.SINGLE,
            is_required=False,
        )
        self.burger_sauce = create_modifier(
            self.burger_group,
            actor=self.partner2,
            name="Барбекю",
            price_delta=Decimal("15.00"),
        )

        # Client user with Kyiv address (~4.4 km from Maidan, near KPI)
        self.client_user = register_client(
            email="client1@example.com",
            password="StrongPassword123!",
            full_name="Олена Коваленко",
            phone="+380991234567",
        )
        self.client_lat = Decimal("50.449600")
        self.client_lng = Decimal("30.461400")
        update_client_delivery_address(
            self.client_user,
            delivery_lat=self.client_lat,
            delivery_lng=self.client_lng,
            delivery_address_text="пр. Берестейський, 37",
        )

        self.http = Client()
        self.http.force_login(self.client_user)

    # ------------------------------------------------------------------
    # 1. Server-side Cart Tests
    # ------------------------------------------------------------------

    def test_cart_persists_in_db_across_sessions(self) -> None:
        """Cart is stored in PostgreSQL and survives logout/login sessions."""
        resp = self.http.post(
            reverse("orders:cart_add"),
            data=json.dumps(
                {
                    "menu_item_id": self.pizza.pk,
                    "modifier_ids": [self.size_40.pk, self.cheese.pk],
                    "quantity": 2,
                }
            ),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["data"]["cart_items_count"], 2)

        # Logout and log back in with a fresh session.
        self.http.post(reverse("accounts:logout"))
        login_resp = self.http.post(
            reverse("accounts:login"),
            {"email": "client1@example.com", "password": "StrongPassword123!"},
        )
        self.assertEqual(login_resp.status_code, 302)

        cart_resp = self.http.get(reverse("orders:cart"))
        self.assertEqual(cart_resp.status_code, 200)
        self.assertContains(cart_resp, "Маргарита")
        self.assertContains(cart_resp, "40 см")
        self.assertContains(cart_resp, "Подвійний сир")
        self.assertContains(cart_resp, "500,00 грн")
        self.assertEqual(cart_resp.context["summary"].items_total, Decimal("500.00"))

    def test_configuration_key_merges_same_modifiers_any_order_and_separates_different(self) -> None:
        """Identical modifier sets in any order merge; different sets form separate rows."""
        self.assertEqual(make_configuration_key([12, 3, 7, 3]), "3-7-12")
        self.assertEqual(make_configuration_key([]), "")

        line1 = add_to_cart(
            self.client_user,
            menu_item_id=self.pizza.pk,
            modifier_ids=[self.olives.pk, self.size_40.pk, self.cheese.pk],
            quantity=1,
        )
        line2 = add_to_cart(
            self.client_user,
            menu_item_id=self.pizza.pk,
            modifier_ids=[self.cheese.pk, self.olives.pk, self.size_40.pk],
            quantity=2,
        )
        # Merged into the same CartItem
        self.assertEqual(line1.pk, line2.pk)
        self.assertEqual(line2.quantity, 3)

        # Different configuration creates a distinct CartItem
        line3 = add_to_cart(
            self.client_user,
            menu_item_id=self.pizza.pk,
            modifier_ids=[self.size_30.pk],
            quantity=1,
        )
        self.assertNotEqual(line1.pk, line3.pk)
        self.assertEqual(CartItem.objects.filter(cart__client=self.client_user).count(), 2)

    def test_cart_venue_conflict_and_replace_and_clear_resets_venue(self) -> None:
        """Adding from a second venue raises CartVenueConflict; replace_venue=True swaps cleanly."""
        add_to_cart(self.client_user, menu_item_id=self.cola.pk, quantity=1)
        cart = get_or_create_cart(self.client_user)
        self.assertEqual(cart.venue_id, self.venue1.pk)

        # Conflict via service
        with self.assertRaises(CartVenueConflict):
            add_to_cart(self.client_user, menu_item_id=self.burger.pk, quantity=1)
        self.assertEqual(CartItem.objects.filter(cart=cart).count(), 1)

        # Conflict via AJAX endpoint returns HTTP 409
        conflict_resp = self.http.post(
            reverse("orders:cart_add"),
            data=json.dumps({"menu_item_id": self.burger.pk, "quantity": 1}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(conflict_resp.status_code, 409)
        self.assertEqual(conflict_resp.json()["error"]["code"], "cart_venue_conflict")

        # Replace venue succeeds
        new_item = add_to_cart(
            self.client_user,
            menu_item_id=self.burger.pk,
            quantity=2,
            replace_venue=True,
        )
        cart.refresh_from_db()
        self.assertEqual(cart.venue_id, self.venue2.pk)
        self.assertEqual(CartItem.objects.filter(cart=cart).count(), 1)
        self.assertEqual(new_item.menu_item_id, self.burger.pk)

        # Removing last item resets Cart.venue to NULL
        remove_cart_item(self.client_user, cart_item_id=new_item.pk)
        cart.refresh_from_db()
        self.assertIsNone(cart.venue_id)
        self.assertEqual(cart.items.count(), 0)

        # Updating quantity to 0 also resets Cart.venue
        added_again = add_to_cart(self.client_user, menu_item_id=self.cola.pk, quantity=1)
        result = update_cart_item_quantity(
            self.client_user, cart_item_id=added_again.pk, quantity=0
        )
        self.assertIsNone(result)
        cart.refresh_from_db()
        self.assertIsNone(cart.venue_id)

        # Explicit clear_cart resets Cart.venue
        add_to_cart(self.client_user, menu_item_id=self.cola.pk, quantity=2)
        clear_cart(self.client_user)
        cart.refresh_from_db()
        self.assertIsNone(cart.venue_id)

    # ------------------------------------------------------------------
    # 2. Modifier Rules & Stop-List Tests
    # ------------------------------------------------------------------

    def test_modifier_validation_single_required_and_foreign_item(self) -> None:
        """Enforce single <= 1, required >= 1, and forbid modifiers from another MenuItem."""
        # Missing required group (Size)
        with self.assertRaises(ValidationFailed):
            add_to_cart(
                self.client_user,
                menu_item_id=self.pizza.pk,
                modifier_ids=[self.cheese.pk],
                quantity=1,
            )

        # Two choices in a single-choice group
        with self.assertRaises(ValidationFailed):
            add_to_cart(
                self.client_user,
                menu_item_id=self.pizza.pk,
                modifier_ids=[self.size_30.pk, self.size_40.pk],
                quantity=1,
            )

        # Modifier from a different MenuItem (burger sauce on pizza)
        with self.assertRaises(ValidationFailed):
            add_to_cart(
                self.client_user,
                menu_item_id=self.pizza.pk,
                modifier_ids=[self.size_30.pk, self.burger_sauce.pk],
                quantity=1,
            )

        # Required multiple group must have >= 1
        req_multi = create_modifier_group(
            self.cola,
            actor=self.partner1,
            name="Лід/Лимон",
            selection_type=ModifierSelectionType.MULTIPLE,
            is_required=True,
        )
        ice = create_modifier(
            req_multi, actor=self.partner1, name="З льодом", price_delta=Decimal("0.00")
        )
        with self.assertRaises(ValidationFailed):
            add_to_cart(self.client_user, menu_item_id=self.cola.pk, modifier_ids=[], quantity=1)
        ok = add_to_cart(self.client_user, menu_item_id=self.cola.pk, modifier_ids=[ice.pk], quantity=1)
        self.assertEqual(ok.quantity, 1)

    def test_stop_list_blocks_add_and_rechecks_at_checkout(self) -> None:
        """Stop-listed items/modifiers cannot be added or checked out."""
        # Stop-listed item cannot be added
        toggle_item_availability(self.cola, actor=self.partner1)
        with self.assertRaises(ValidationFailed):
            add_to_cart(self.client_user, menu_item_id=self.cola.pk, quantity=1)
        toggle_item_availability(self.cola, actor=self.partner1)  # restore

        # Stop-listed modifier cannot be added
        toggle_modifier_availability(self.cheese, actor=self.partner1)
        with self.assertRaises(ValidationFailed):
            add_to_cart(
                self.client_user,
                menu_item_id=self.pizza.pk,
                modifier_ids=[self.size_40.pk, self.cheese.pk],
                quantity=1,
            )
        toggle_modifier_availability(self.cheese, actor=self.partner1)  # restore

        # Add while available, prepare checkout, then stop-list item before POST
        add_to_cart(
            self.client_user,
            menu_item_id=self.pizza.pk,
            modifier_ids=[self.size_40.pk, self.cheese.pk],
            quantity=1,
        )
        session = self.http.session
        prepared = prepare_checkout(self.client_user, session)

        toggle_item_availability(self.pizza, actor=self.partner1)
        with self.assertRaises(ValidationFailed):
            create_order_from_cart(
                self.client_user,
                checkout_token=prepared.checkout_token,
                payment_method=PaymentMethod.CASH,
                address_lat=self.client_lat,
                address_lng=self.client_lng,
                address_text="пр. Берестейський, 37",
                contact_phone="+380991234567",
                session=session,
            )
        self.assertEqual(Order.objects.count(), 0)

        # Restore item, stop-list modifier -> also blocked at checkout
        toggle_item_availability(self.pizza, actor=self.partner1)
        toggle_modifier_availability(self.cheese, actor=self.partner1)
        with self.assertRaises(ValidationFailed):
            create_order_from_cart(
                self.client_user,
                checkout_token=prepared.checkout_token,
                payment_method=PaymentMethod.CASH,
                address_lat=self.client_lat,
                address_lng=self.client_lng,
                address_text="пр. Берестейський, 37",
                contact_phone="+380991234567",
                session=session,
            )
        self.assertEqual(Order.objects.count(), 0)

    # ------------------------------------------------------------------
    # 3. Checkout, Pricing, GeneratedFields, Drift & Guards
    # ------------------------------------------------------------------

    def test_checkout_ignores_posted_prices_and_computes_generated_fields(self) -> None:
        """Server ignores tampered POST prices, applies formula, and sets GeneratedFields."""
        add_to_cart(
            self.client_user,
            menu_item_id=self.pizza.pk,
            modifier_ids=[self.size_40.pk, self.cheese.pk],
            quantity=2,
        )
        # GET checkout pre-fills contact_phone from user.phone
        get_resp = self.http.get(reverse("orders:checkout"))
        self.assertEqual(get_resp.status_code, 200)
        form = get_resp.context["form"]
        self.assertEqual(form.initial["contact_phone"], "+380991234567")
        token = form.initial["checkout_token"]

        # Attempt to tamper prices via extra POST fields
        post_resp = self.http.post(
            reverse("orders:checkout"),
            {
                "checkout_token": str(token),
                "delivery_lat": str(self.client_lat),
                "delivery_lng": str(self.client_lng),
                "delivery_address_text": "пр. Берестейський, 37, кв. 10",
                "contact_phone": "+380991234567",
                "payment_method": PaymentMethod.CARD,
                "customer_comment": "Без дзвінка",
                # Tampered fields that server MUST ignore:
                "items_total": "1.00",
                "delivery_fee": "0.00",
                "total": "1.00",
                "price": "0.01",
            },
        )
        self.assertEqual(post_resp.status_code, 302)
        order = Order.objects.get()
        self.assertRedirects(
            post_resp, reverse("orders:detail", kwargs={"order_id": order.pk})
        )

        # Verify server calculations & PostgreSQL GeneratedFields
        expected_distance = haversine_km(
            self.venue1.latitude, self.venue1.longitude, self.client_lat, self.client_lng
        )
        expected_fee = calculate_delivery_fee(
            expected_distance,
            delivery_base_fee=Decimal("40.00"),
            delivery_fee_per_km=Decimal("10.00"),
        )
        self.assertEqual(order.distance_km, expected_distance)
        self.assertEqual(order.items_total, Decimal("500.00"))  # (180 + 40 + 30) * 2
        self.assertEqual(order.delivery_fee, expected_fee)
        self.assertEqual(order.total, Decimal("500.00") + expected_fee)
        self.assertEqual(order.payment_method, PaymentMethod.CARD)
        self.assertEqual(order.payment_status, PaymentStatus.PAID)
        self.assertEqual(order.status, OrderStatus.PENDING_PARTNER)
        self.assertEqual(order.commission_percent, Decimal("15.00"))

        order_item = order.items.get()
        self.assertEqual(order_item.base_price, Decimal("180.00"))
        self.assertEqual(order_item.modifiers_price, Decimal("70.00"))
        self.assertEqual(order_item.unit_price, Decimal("250.00"))  # GeneratedField
        self.assertEqual(order_item.line_total, Decimal("500.00"))  # GeneratedField
        self.assertEqual(order_item.modifiers.count(), 2)

        # Cart cleared after checkout
        cart = Cart.objects.get(client=self.client_user)
        self.assertIsNone(cart.venue_id)
        self.assertEqual(cart.items.count(), 0)

    def test_checkout_blocks_excessive_distance_and_closed_or_paused_venue(self) -> None:
        """Distance > max_delivery_distance_km, closed schedule, and manual pause block checkout."""
        add_to_cart(self.client_user, menu_item_id=self.cola.pk, quantity=2)

        # Point in Lviv (~468 km from Kyiv) -> blocked
        with self.assertRaises(ValidationFailed) as cm:
            prepare_checkout(
                self.client_user,
                self.http.session,
                delivery_lat=Decimal("49.839700"),
                delivery_lng=Decimal("24.029700"),
            )
        self.assertIn("перевищує максимально допустиму", cm.exception.message)

        # Manual pause -> blocked
        set_accepting_orders(self.venue1, actor=self.partner1, is_accepting_orders=False)
        with self.assertRaises(ValidationFailed):
            prepare_checkout(self.client_user, self.http.session)
        set_accepting_orders(self.venue1, actor=self.partner1, is_accepting_orders=True)

        # Closed working hours -> blocked
        _set_venue_closed_all_week(self.venue1)
        with self.assertRaises(ValidationFailed):
            prepare_checkout(self.client_user, self.http.session)
        _set_venue_all_day(self.venue1)

    def test_price_change_between_get_and_post_requires_reconfirmation(self) -> None:
        """If menu item price changes between GET and POST, checkout rejects & issues fresh token."""
        add_to_cart(self.client_user, menu_item_id=self.cola.pk, quantity=2)

        get_resp = self.http.get(reverse("orders:checkout"))
        self.assertEqual(get_resp.status_code, 200)
        old_token = get_resp.context["form"].initial["checkout_token"]

        # Partner raises Cola price from 45.00 to 60.00 after client loaded checkout page
        update_menu_item(
            self.cola,
            actor=self.partner1,
            section=self.section1,
            name="Кола",
            price=Decimal("60.00"),
        )

        # First POST with stale quote must NOT create an order; re-renders with new token
        post_stale = self.http.post(
            reverse("orders:checkout"),
            {
                "checkout_token": str(old_token),
                "delivery_lat": str(self.client_lat),
                "delivery_lng": str(self.client_lng),
                "delivery_address_text": "пр. Берестейський, 37",
                "contact_phone": "+380991234567",
                "payment_method": PaymentMethod.CASH,
            },
        )
        self.assertEqual(post_stale.status_code, 200)
        self.assertEqual(Order.objects.count(), 0)
        self.assertContains(post_stale, "Підсумок замовлення оновлено")
        new_token = post_stale.context["form"].initial["checkout_token"]
        self.assertNotEqual(str(old_token), str(new_token))

        # Re-confirmation with the refreshed token succeeds at the new price (120.00)
        post_fresh = self.http.post(
            reverse("orders:checkout"),
            {
                "checkout_token": str(new_token),
                "delivery_lat": str(self.client_lat),
                "delivery_lng": str(self.client_lng),
                "delivery_address_text": "пр. Берестейський, 37",
                "contact_phone": "+380991234567",
                "payment_method": PaymentMethod.CASH,
            },
        )
        self.assertEqual(post_fresh.status_code, 302)
        order = Order.objects.get()
        self.assertEqual(order.items_total, Decimal("120.00"))
        self.assertEqual(order.payment_method, PaymentMethod.CASH)
        self.assertEqual(order.payment_status, PaymentStatus.PENDING)

    def test_contact_phone_required_format_and_open_debt_stub_and_access_isolation(self) -> None:
        """Validate +380XXXXXXXXX phone requirement, open debt hook, and client order isolation."""
        add_to_cart(self.client_user, menu_item_id=self.cola.pk, quantity=1)
        get_resp = self.http.get(reverse("orders:checkout"))
        token = get_resp.context["form"].initial["checkout_token"]

        # Invalid phone rejected
        bad_phone_resp = self.http.post(
            reverse("orders:checkout"),
            {
                "checkout_token": str(token),
                "delivery_lat": str(self.client_lat),
                "delivery_lng": str(self.client_lng),
                "contact_phone": "0991234567",
                "payment_method": PaymentMethod.CASH,
            },
        )
        self.assertEqual(bad_phone_resp.status_code, 200)
        self.assertEqual(Order.objects.count(), 0)
        self.assertContains(bad_phone_resp, "+380XXXXXXXXX")

        # Open debt hook blocks checkout when patched to True (Stage 6 integration seam)
        with patch("orders.checkout_services._has_open_debt", return_value=True):
            with self.assertRaises(OpenDebtError):
                prepare_checkout(self.client_user, self.http.session)

        # Create order cleanly
        session = self.http.session
        prepared = prepare_checkout(self.client_user, session)
        order, created = create_order_from_cart(
            self.client_user,
            checkout_token=prepared.checkout_token,
            payment_method=PaymentMethod.CASH,
            address_lat=self.client_lat,
            address_lng=self.client_lng,
            contact_phone="+380991234567",
            session=session,
        )
        self.assertTrue(created)

        # Another client cannot inspect this order (403)
        other_client = register_client(
            email="other@example.com",
            password="StrongPassword123!",
            full_name="Інший Клієнт",
        )
        other_http = Client()
        other_http.force_login(other_client)
        forbidden_resp = other_http.get(
            reverse("orders:detail", kwargs={"order_id": order.pk})
        )
        self.assertEqual(forbidden_resp.status_code, 403)

        # Owner can see order in history and detail
        hist_resp = self.http.get(reverse("orders:history"))
        self.assertEqual(hist_resp.status_code, 200)
        self.assertContains(hist_resp, f"Замовлення №{order.pk}")

    # ------------------------------------------------------------------
    # 4. Snapshots, SET_NULL, Commission Override & SQL Triggers
    # ------------------------------------------------------------------

    def test_snapshots_survive_catalog_edits_deletes_and_settings_changes(self) -> None:
        """Order snapshots stay intact when menu items/modifiers are edited/deleted or tariffs change."""
        # Set venue-specific commission override
        self.venue1.commission_percent_override = Decimal("12.50")
        self.venue1.save(update_fields=["commission_percent_override"])

        add_to_cart(
            self.client_user,
            menu_item_id=self.pizza.pk,
            modifier_ids=[self.size_40.pk, self.cheese.pk],
            quantity=1,
        )
        session = self.http.session
        prepared = prepare_checkout(self.client_user, session)
        order, _ = create_order_from_cart(
            self.client_user,
            checkout_token=prepared.checkout_token,
            payment_method=PaymentMethod.CARD,
            address_lat=self.client_lat,
            address_lng=self.client_lng,
            address_text="пр. Берестейський, 37",
            contact_phone="+380991234567",
            session=session,
        )
        orig_total = order.total
        orig_fee = order.delivery_fee
        self.assertEqual(order.commission_percent, Decimal("12.50"))

        # Mutate catalog prices/names, PlatformSettings, and venue commission
        self.pizza.name = "Нова Назва Піци"
        self.pizza.price = Decimal("999.00")
        self.pizza.save()
        self.cheese.name = "Дорогий Сир"
        self.cheese.price_delta = Decimal("500.00")
        self.cheese.save()

        self.settings_obj.commission_percent = Decimal("25.00")
        self.settings_obj.delivery_base_fee = Decimal("100.00")
        self.settings_obj.delivery_fee_per_km = Decimal("30.00")
        self.settings_obj.save()
        self.venue1.commission_percent_override = Decimal("20.00")
        self.venue1.save()

        # Delete catalog Modifier and MenuItem (triggers Django ON DELETE SET NULL)
        self.cheese.delete()
        self.pizza.delete()

        # Reload order & snapshot rows — everything must be preserved identically!
        order.refresh_from_db()
        self.assertEqual(order.items_total, Decimal("250.00"))
        self.assertEqual(order.delivery_fee, orig_fee)
        self.assertEqual(order.total, orig_total)
        self.assertEqual(order.commission_percent, Decimal("12.50"))
        self.assertEqual(order.delivery_base_fee, Decimal("40.00"))
        self.assertEqual(order.delivery_fee_per_km, Decimal("10.00"))

        snap_item = order.items.get()
        self.assertIsNone(snap_item.menu_item_id)
        self.assertEqual(snap_item.item_name, "Маргарита")
        self.assertEqual(snap_item.base_price, Decimal("180.00"))
        self.assertEqual(snap_item.modifiers_price, Decimal("70.00"))
        self.assertEqual(snap_item.unit_price, Decimal("250.00"))
        self.assertEqual(snap_item.line_total, Decimal("250.00"))

        snap_mods = list(snap_item.modifiers.order_by("id"))
        self.assertEqual(len(snap_mods), 2)
        cheese_snap = [m for m in snap_mods if m.modifier_name == "Подвійний сир"][0]
        self.assertIsNone(cheese_snap.modifier_id)
        self.assertEqual(cheese_snap.group_name, "Добавки")
        self.assertEqual(cheese_snap.price_delta, Decimal("30.00"))

    def test_sql_triggers_protect_orders_snapshots_and_transition_log(self) -> None:
        """PostgreSQL triggers enforce immutability of orders, snapshots, and transition logs."""
        add_to_cart(
            self.client_user,
            menu_item_id=self.pizza.pk,
            modifier_ids=[self.size_40.pk, self.cheese.pk],
            quantity=1,
        )
        session = self.http.session
        prepared = prepare_checkout(self.client_user, session)
        order, _ = create_order_from_cart(
            self.client_user,
            checkout_token=prepared.checkout_token,
            payment_method=PaymentMethod.CASH,
            address_lat=self.client_lat,
            address_lng=self.client_lng,
            contact_phone="+380991234567",
            session=session,
        )
        snap_item = order.items.get()
        snap_mod = snap_item.modifiers.first()
        assert snap_mod is not None

        # 1. orders_order_guard: forbid DELETE
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                with connection.cursor() as cur:
                    cur.execute("DELETE FROM orders_order WHERE id = %s", [order.pk])

        # 2. orders_order_guard: forbid updating snapshot columns
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Order.objects.filter(pk=order.pk).update(items_total=Decimal("1.00"))

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Order.objects.filter(pk=order.pk).update(
                    commission_percent=Decimal("1.00")
                )

        # 3. orders_order_guard: forbid invalid status jump (pending_partner -> delivered)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                with connection.cursor() as cur:
                    cur.execute(
                        "UPDATE orders_order SET status = 'delivered' WHERE id = %s",
                        [order.pk],
                    )

        # 4. orders_snapshot_guard: forbid UPDATE/DELETE on OrderItem & OrderItemModifier
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                OrderItem.objects.filter(pk=snap_item.pk).update(item_name="Змінено")

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                with connection.cursor() as cur:
                    cur.execute(
                        "DELETE FROM orders_orderitem WHERE id = %s", [snap_item.pk]
                    )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                OrderItemModifier.objects.filter(pk=snap_mod.pk).update(
                    price_delta=Decimal("99.00")
                )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                with connection.cursor() as cur:
                    cur.execute(
                        "DELETE FROM orders_orderitemmodifier WHERE id = %s",
                        [snap_mod.pk],
                    )

        # 5. sd_forbid_mutation on OrderStatusTransition: forbid UPDATE and DELETE
        log_entry = OrderStatusTransition.objects.create(
            order=order,
            code=Transition.PARTNER_CONFIRM,
            from_status=OrderStatus.PENDING_PARTNER,
            to_status=OrderStatus.PROCESSING,
            actor_role=ActorRole.PARTNER,
            actor=self.partner1,
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                OrderStatusTransition.objects.filter(pk=log_entry.pk).update(
                    reason_text="Підробка"
                )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                with connection.cursor() as cur:
                    cur.execute(
                        "DELETE FROM orders_orderstatustransition WHERE id = %s",
                        [log_entry.pk],
                    )

        # 6. orders_order_guard: final order is completely frozen
        now = timezone.now()
        Order.objects.filter(pk=order.pk).update(
            status=OrderStatus.CANCELLED,
            closed_at=now,
            closed_by_role=ActorRole.CLIENT,
            closed_by=self.client_user,
            outcome_reason_code=ReasonCode.CLIENT_CANCELLED,
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Order.objects.filter(pk=order.pk).update(customer_comment="Після закриття")

    def test_db_check_and_partial_unique_active_courier_constraints(self) -> None:
        """Verify DB CHECK constraints and orders_order_one_active_per_courier partial unique index."""
        courier_user = register_courier(
            email="courier1@example.com",
            password="StrongPassword123!",
            full_name="Ігор Кур'єр",
            phone="+380631112233",
            transport_type=CourierTransportType.BICYCLE,
        )
        courier_user = verify_user(courier_user)
        courier_profile = CourierProfile.objects.get(user=courier_user)
        now = timezone.now()

        # Invalid payment_status for card (pending not allowed for card) -> CHECK fails
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Order.objects.create(
                    checkout_token=uuid.uuid4(),
                    client=self.client_user,
                    venue=self.venue1,
                    status=OrderStatus.PENDING_PARTNER,
                    payment_method=PaymentMethod.CARD,
                    payment_status=PaymentStatus.PENDING,
                    delivery_lat=self.client_lat,
                    delivery_lng=self.client_lng,
                    contact_phone="+380991234567",
                    distance_km=Decimal("4.00"),
                    items_total=Decimal("100.00"),
                    delivery_base_fee=Decimal("40.00"),
                    delivery_fee_per_km=Decimal("10.00"),
                    delivery_fee=Decimal("80.00"),
                    commission_percent=Decimal("15.00"),
                )

        # Mismatched delivery_fee formula -> CHECK fails
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Order.objects.create(
                    checkout_token=uuid.uuid4(),
                    client=self.client_user,
                    venue=self.venue1,
                    status=OrderStatus.PENDING_PARTNER,
                    payment_method=PaymentMethod.CASH,
                    payment_status=PaymentStatus.PENDING,
                    delivery_lat=self.client_lat,
                    delivery_lng=self.client_lng,
                    contact_phone="+380991234567",
                    distance_km=Decimal("4.00"),
                    items_total=Decimal("100.00"),
                    delivery_base_fee=Decimal("40.00"),
                    delivery_fee_per_km=Decimal("10.00"),
                    delivery_fee=Decimal("99.00"),  # should be 80.00
                    commission_percent=Decimal("15.00"),
                )

        # Partial unique index orders_order_one_active_per_courier:
        # First active order for courier succeeds
        Order.objects.create(
            checkout_token=uuid.uuid4(),
            client=self.client_user,
            venue=self.venue1,
            courier=courier_profile,
            status=OrderStatus.COURIER_ASSIGNED,
            payment_method=PaymentMethod.CASH,
            payment_status=PaymentStatus.PENDING,
            delivery_lat=self.client_lat,
            delivery_lng=self.client_lng,
            contact_phone="+380991234567",
            distance_km=Decimal("4.00"),
            items_total=Decimal("100.00"),
            delivery_base_fee=Decimal("40.00"),
            delivery_fee_per_km=Decimal("10.00"),
            delivery_fee=Decimal("80.00"),
            commission_percent=Decimal("15.00"),
            confirmed_at=now,
            courier_assigned_at=now,
        )

        # Second active order for the SAME courier violates partial unique index
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Order.objects.create(
                    checkout_token=uuid.uuid4(),
                    client=self.client_user,
                    venue=self.venue1,
                    courier=courier_profile,
                    status=OrderStatus.IN_DELIVERY,
                    payment_method=PaymentMethod.CASH,
                    payment_status=PaymentStatus.PENDING,
                    delivery_lat=self.client_lat,
                    delivery_lng=self.client_lng,
                    contact_phone="+380991234567",
                    distance_km=Decimal("4.00"),
                    items_total=Decimal("120.00"),
                    delivery_base_fee=Decimal("40.00"),
                    delivery_fee_per_km=Decimal("10.00"),
                    delivery_fee=Decimal("80.00"),
                    commission_percent=Decimal("15.00"),
                    confirmed_at=now,
                    ready_at=now,
                    courier_assigned_at=now,
                    picked_up_at=now,
                )

        # Delivered (non-active) order for the same courier IS allowed
        delivered = Order.objects.create(
            checkout_token=uuid.uuid4(),
            client=self.client_user,
            venue=self.venue1,
            courier=courier_profile,
            status=OrderStatus.DELIVERED,
            payment_method=PaymentMethod.CARD,
            payment_status=PaymentStatus.PAID,
            delivery_lat=self.client_lat,
            delivery_lng=self.client_lng,
            contact_phone="+380991234567",
            distance_km=Decimal("4.00"),
            items_total=Decimal("150.00"),
            delivery_base_fee=Decimal("40.00"),
            delivery_fee_per_km=Decimal("10.00"),
            delivery_fee=Decimal("80.00"),
            commission_percent=Decimal("15.00"),
            confirmed_at=now,
            ready_at=now,
            courier_assigned_at=now,
            picked_up_at=now,
            closed_at=now,
            closed_by_role=ActorRole.COURIER,
            closed_by=courier_user,
        )
        self.assertEqual(delivered.status, OrderStatus.DELIVERED)

    # ------------------------------------------------------------------
    # 5. Sequential Idempotency Test
    # ------------------------------------------------------------------

    def test_sequential_duplicate_post_same_checkout_token_creates_single_order(self) -> None:
        """Repeating the exact checkout POST returns redirect to the same single order."""
        add_to_cart(self.client_user, menu_item_id=self.cola.pk, quantity=2)

        get_resp = self.http.get(reverse("orders:checkout"))
        token = str(get_resp.context["form"].initial["checkout_token"])
        post_data = {
            "checkout_token": token,
            "delivery_lat": str(self.client_lat),
            "delivery_lng": str(self.client_lng),
            "delivery_address_text": "пр. Берестейський, 37",
            "contact_phone": "+380991234567",
            "payment_method": PaymentMethod.CASH,
        }

        resp1 = self.http.post(reverse("orders:checkout"), post_data)
        resp2 = self.http.post(reverse("orders:checkout"), post_data)

        self.assertEqual(Order.objects.count(), 1)
        order = Order.objects.get()
        expected_url = reverse("orders:detail", kwargs={"order_id": order.pk})
        self.assertRedirects(resp1, expected_url)
        self.assertRedirects(resp2, expected_url)

    def test_cart_add_blocks_external_open_redirect_in_next_and_referer(self) -> None:
        """`cart_add_view` rejects protocol-relative or external `next` / `HTTP_REFERER` URLs."""
        for malicious_url in ("//evil.example/phish", "https://evil.example/phish"):
            with self.subTest(next_url=malicious_url):
                resp = self.http.post(
                    reverse("orders:cart_add"),
                    data={
                        "menu_item_id": self.cola.pk,
                        "quantity": 1,
                        "next": malicious_url,
                    },
                    HTTP_REFERER="https://evil.example/referer",
                )
                self.assertEqual(resp.status_code, 302)
                self.assertEqual(resp["Location"], reverse("orders:cart"))

        # Even on DomainError (invalid menu_item_id), malicious `next` is ignored safely.
        resp_err = self.http.post(
            reverse("orders:cart_add"),
            data={"menu_item_id": 999999, "quantity": 1, "next": "//evil.example/phish"},
        )
        self.assertEqual(resp_err.status_code, 302)
        self.assertEqual(resp_err["Location"], reverse("orders:cart"))

        # Safe local relative path in `next` is preserved.
        local_url = reverse("catalog:venue_detail", args=[self.venue1.pk])
        resp_local = self.http.post(
            reverse("orders:cart_add"),
            data={"menu_item_id": self.cola.pk, "quantity": 1, "next": local_url},
        )
        self.assertEqual(resp_local.status_code, 302)
        self.assertEqual(resp_local["Location"], local_url)


class ParallelCheckoutIdempotencyTestCase(TransactionTestCase):
    """Real PostgreSQL concurrency test for simultaneous duplicate checkout POSTs."""

    def setUp(self) -> None:
        PlatformSettings.load()
        self.category = VenueCategory.objects.create(
            name="Ресторани",
            slug="restaurants-concurrency",
            sort_order=1,
            is_active=True,
        )
        self.partner, self.venue = _create_venue_fixture(
            email="partner-par@example.com",
            venue_name="Ресторан Паралель",
            category=self.category,
        )
        self.section = create_menu_section(
            self.venue, actor=self.partner, name="Основні страви"
        )
        self.dish = create_menu_item(
            self.section,
            actor=self.partner,
            name="Борщ",
            price=Decimal("160.00"),
        )
        self.client_user = register_client(
            email="client-par@example.com",
            password="StrongPassword123!",
            full_name="Тарас Шевченко",
            phone="+380671234567",
        )
        self.client_lat = Decimal("50.451000")
        self.client_lng = Decimal("30.520000")
        update_client_delivery_address(
            self.client_user,
            delivery_lat=self.client_lat,
            delivery_lng=self.client_lng,
            delivery_address_text="вул. Софіївська, 5",
        )

    def test_parallel_checkout_post_same_token_creates_exactly_one_order(self) -> None:
        """Two threads posting the same checkout_token simultaneously create exactly 1 Order."""
        add_to_cart(self.client_user, menu_item_id=self.dish.pk, quantity=2)

        # Prepare quote and extract token + session cookie for parallel HTTP clients.
        prep_client = Client()
        prep_client.force_login(self.client_user)
        get_resp = prep_client.get(reverse("orders:checkout"))
        self.assertEqual(get_resp.status_code, 200)
        token = str(get_resp.context["form"].initial["checkout_token"])
        session_cookie = prep_client.cookies["sessionid"].value

        post_data = {
            "checkout_token": token,
            "delivery_lat": str(self.client_lat),
            "delivery_lng": str(self.client_lng),
            "delivery_address_text": "вул. Софіївська, 5",
            "contact_phone": "+380671234567",
            "payment_method": PaymentMethod.CARD,
        }

        barrier = threading.Barrier(2)
        results: list[tuple[int, str | None]] = []
        errors: list[BaseException] = []
        lock = threading.Lock()

        def worker() -> None:
            close_old_connections()
            try:
                worker_client = Client()
                worker_client.cookies["sessionid"] = session_cookie
                barrier.wait(timeout=10)
                resp = worker_client.post(reverse("orders:checkout"), post_data)
                with lock:
                    results.append((resp.status_code, resp.get("Location")))
            except BaseException as exc:  # pragma: no cover - surfaced in assertion
                with lock:
                    errors.append(exc)
            finally:
                close_old_connections()

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)

        self.assertEqual(errors, [], f"Unexpected thread errors: {errors}")
        self.assertEqual(len(results), 2)
        self.assertEqual(Order.objects.count(), 1)

        order = Order.objects.get()
        expected_location = reverse("orders:detail", kwargs={"order_id": order.pk})
        for status_code, location in results:
            self.assertEqual(status_code, 302)
            self.assertEqual(location, expected_location)
