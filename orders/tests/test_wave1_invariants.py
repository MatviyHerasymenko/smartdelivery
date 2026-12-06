"""PostgreSQL tests for Wave 1 invariants: PIN, phone diagnostics, masking, min order, A1/A3/A5/A6/A10, C4/C5."""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.test import Client, TestCase
from django.utils import timezone

from accounts.models import CourierProfile, CourierTransportType, User
from accounts.services import (
    register_client,
    register_courier,
    register_partner,
    set_user_active,
    verify_user,
)
from catalog.models import ModifierSelectionType, Venue, VenueCategory, WorkingHours, WorkingHoursMode
from catalog.services import (
    create_menu_item,
    create_menu_section,
    create_modifier,
    create_modifier_group,
    delete_modifier,
    set_venue_active,
    toggle_modifier_availability,
    update_venue_profile,
)
from core.exceptions import ValidationFailed
from core.models import PlatformSettings
from core.timeutils import kyiv_now
from core.validators import validate_ua_phone
from courier.selectors import get_active_order_poll_payload
from courier.services import accept_order, deliver_order, pickup_order, refuse_order, set_courier_online_status
from orders.cart_services import add_to_cart, get_or_create_cart
from orders.checkout_services import create_order_from_cart
from orders.constants import OrderStatus, PaymentMethod
from orders.models import CartItem, Order
from orders.pricing import build_cart_summary, build_checkout_quote
from orders.selectors import get_client_order_status_payload, get_partner_orders_poll_payload
from orders.services import (
    MAX_DELIVERY_PIN_ATTEMPTS,
    admin_confirm_delivery_override,
    admin_reset_delivery_pin_attempts,
    confirm_order,
    expire_order_if_overdue,
    get_order_sla_info,
    mark_order_ready,
)


class Wave1InvariantsTests(TestCase):
    """Comprehensive verification of Wave 1 business invariants and bug fixes."""

    def setUp(self) -> None:
        self.admin = User.objects.create_superuser(
            email="w1.admin@example.com",
            password="AdminPassword123!",
            full_name="Адмін Хвилі 1",
        )
        self.category = VenueCategory.objects.create(
            name="Піцерії W1",
            slug="pizzerias-w1",
            sort_order=1,
            is_active=True,
        )
        self.partner = register_partner(
            email="w1.partner@example.com",
            password="PartnerPassword123!",
            full_name="Партнер W1",
            venue_data={
                "name": "Неаполь W1",
                "category": self.category,
                "phone": "+380501112233",
                "address_text": "м. Київ, вул. Хрещатик, 10",
                "latitude": Decimal("50.450100"),
                "longitude": Decimal("30.523400"),
            },
        )
        self.partner = verify_user(self.partner, actor=self.admin)
        self.venue = Venue.objects.get(owner=self.partner)
        WorkingHours.objects.filter(venue=self.venue).update(
            mode=WorkingHoursMode.ALL_DAY,
            opens_at=None,
            closes_at=None,
        )
        self.section = create_menu_section(self.venue, actor=self.partner, name="Піца")
        self.item = create_menu_item(
            self.section,
            actor=self.partner,
            name="Маргарита",
            price=Decimal("100.00"),
        )
        self.client_user = register_client(
            email="w1.client@example.com",
            password="ClientPassword123!",
            full_name="Клієнт W1",
            phone="+380509998877",
        )
        self.courier = register_courier(
            email="w1.courier@example.com",
            password="CourierPassword123!",
            full_name="Кур'єр Олексій",
            phone="+380671234567",
            transport_type=CourierTransportType.BICYCLE,
        )
        self.courier = verify_user(self.courier, actor=self.admin)
        set_courier_online_status(self.courier, True)

    def _checkout_one_item(
        self,
        *,
        payment_method: str = PaymentMethod.CARD,
        cash_change_from: Decimal | None = None,
    ) -> Order:
        add_to_cart(self.client_user, menu_item_id=self.item.pk, quantity=1)
        order, created = create_order_from_cart(
            self.client_user,
            checkout_token=uuid.uuid4(),
            payment_method=payment_method,
            address_lat=Decimal("50.454700"),
            address_lng=Decimal("30.523800"),
            address_text="м. Київ, вул. Прорізна, 8",
            delivery_entrance="2",
            delivery_floor="5",
            delivery_apartment="42",
            delivery_intercom="42К",
            contact_phone="+380509998877",
            comment="Без цибулі",
            courier_comment="Код хвіртки 1234",
            cash_change_from=cash_change_from,
        )
        self.assertTrue(created)
        return order

    def test_d1_phone_validator_diagnostic_messages(self) -> None:
        validate_ua_phone("+380501234567")

        with self.assertRaises(DjangoValidationError) as ctx_short:
            validate_ua_phone("+38050123")
        self.assertIn("5 із 9", ctx_short.exception.messages[0])

        with self.assertRaises(DjangoValidationError) as ctx_long:
            validate_ua_phone("+38050123456789")
        self.assertIn("11 із 9", ctx_long.exception.messages[0])

        with self.assertRaises(DjangoValidationError) as ctx_prefix:
            validate_ua_phone("0501234567")
        self.assertIn("+380", ctx_prefix.exception.messages[0])

        with self.assertRaises(DjangoValidationError) as ctx_spaces:
            validate_ua_phone("+380 50 123 45 67")
        self.assertIn("пробіл", ctx_spaces.exception.messages[0].lower())

    def test_c2_delivery_pin_verification_attempts_lock_reset_and_admin_override(self) -> None:
        order = self._checkout_one_item(payment_method=PaymentMethod.CARD)
        self.assertRegex(order.delivery_pin, r"^[0-9]{4}$")

        # Snapshot trigger freezes delivery_pin and structured address fields.
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Order.objects.filter(pk=order.pk).update(delivery_pin="0000")

        confirm_order(order.pk, self.partner, estimated_prep_minutes=30)
        mark_order_ready(order.pk, self.partner)
        accept_order(order.pk, self.courier)
        pickup_order(order.pk, self.courier)

        # Client sees PIN during in_delivery; courier and partner NEVER receive delivery_pin.
        client_payload = get_client_order_status_payload(order.pk, self.client_user)
        self.assertEqual(client_payload["delivery_pin"], order.delivery_pin)
        courier_profile = CourierProfile.objects.get(user=self.courier)
        courier_payload = get_active_order_poll_payload(courier_profile)
        self.assertNotIn("delivery_pin", courier_payload["order"])
        partner_payload = get_partner_orders_poll_payload(self.venue)
        self.assertNotIn("delivery_pin", partner_payload["active"][0])

        wrong_pin = "9999" if order.delivery_pin != "9999" else "1111"
        for expected_attempt in range(1, MAX_DELIVERY_PIN_ATTEMPTS + 1):
            with self.assertRaises(ValidationFailed):
                deliver_order(order.pk, self.courier, delivery_pin=wrong_pin, require_pin=True)
            order.refresh_from_db()
            self.assertEqual(order.delivery_pin_attempts, expected_attempt)

        # Locked even with correct PIN until admin resets attempts or executes override.
        with self.assertRaises(ValidationFailed):
            deliver_order(order.pk, self.courier, delivery_pin=order.delivery_pin, require_pin=True)

        admin_reset_delivery_pin_attempts(order.pk, self.admin)
        order.refresh_from_db()
        self.assertEqual(order.delivery_pin_attempts, 0)

        # Admin override completes T13 cleanly with audit note.
        t13_log = admin_confirm_delivery_override(
            order.pk,
            self.admin,
            "Клієнт підтвердив отримання телефоном, телефон розрядився",
        )
        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatus.DELIVERED)
        self.assertIn(self.admin.email, t13_log.reason_text)

        # C3: after FINAL_STATUSES, courier personal phone is masked for client & partner history.
        final_client_payload = get_client_order_status_payload(order.pk, self.client_user)
        self.assertIsNone(final_client_payload["courier"]["phone"])
        self.assertTrue(final_client_payload["courier"]["phone_masked"])
        self.assertIsNone(final_client_payload["delivery_pin"])

        final_partner_payload = get_partner_orders_poll_payload(self.venue)
        self.assertEqual(final_partner_payload["history"][0]["contact_phone"], "")
        self.assertEqual(final_partner_payload["history"][0]["courier"]["phone"], "")

    def test_c5_requeue_grace_window_prevents_instant_t8_and_sla_detection(self) -> None:
        now = timezone.now()
        order = self._checkout_one_item()
        confirm_order(order.pk, self.partner, now=now - timedelta(minutes=35))
        accept_order(order.pk, self.courier, now=now - timedelta(minutes=30))
        # Courier refuses just 2 minutes ago -> grace window (15m) protects order from instant T8!
        refuse_order(order.pk, self.courier, "Зламався велосипед", now=now - timedelta(minutes=2))

        self.assertIsNone(expire_order_if_overdue(order.pk, now=now))
        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatus.PROCESSING)

        # After grace window elapses (16 minutes after release), T8 expires it cleanly.
        self.assertIsNotNone(expire_order_if_overdue(order.pk, now=now + timedelta(minutes=16)))
        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatus.CANCELLED)

        # SLA overdue check for in_delivery.
        order2 = self._checkout_one_item()
        confirm_order(order2.pk, self.partner, now=now - timedelta(minutes=60))
        mark_order_ready(order2.pk, self.partner, now=now - timedelta(minutes=55))
        accept_order(order2.pk, self.courier, now=now - timedelta(minutes=58))
        pickup_order(order2.pk, self.courier, now=now - timedelta(minutes=50))
        order2.refresh_from_db()
        sla = get_order_sla_info(order2, PlatformSettings.load(), now=now)
        self.assertTrue(sla["is_sla_overdue"])
        self.assertEqual(sla["sla_stage"], "delivery")

    def test_c6_minimum_order_amount_checked_against_items_total_only(self) -> None:
        self.venue.min_order_amount = Decimal("150.00")
        self.venue.save(update_fields=["min_order_amount"])

        # Item is 100.00 грн; even though total with delivery >= 145 грн, items_total < 150.00 -> blocked!
        add_to_cart(self.client_user, menu_item_id=self.item.pk, quantity=1)
        cart = get_or_create_cart(self.client_user)
        summary = build_cart_summary(cart)
        self.assertEqual(summary.min_order_amount, Decimal("150.00"))
        self.assertEqual(summary.min_order_shortfall, Decimal("50.00"))

        with self.assertRaises(ValidationFailed) as ctx:
            build_checkout_quote(
                cart,
                delivery_lat=Decimal("50.454700"),
                delivery_lng=Decimal("30.523800"),
            )
        self.assertIn("150.00", ctx.exception.message)

    def test_a1_delete_modifier_resyncs_cart_configuration_key_and_merges_duplicates(self) -> None:
        group = create_modifier_group(
            self.item,
            actor=self.partner,
            name="Добавки",
            selection_type=ModifierSelectionType.MULTIPLE,
            is_required=False,
        )
        mod_cheese = create_modifier(group, actor=self.partner, name="Сир", price_delta=Decimal("25.00"))
        add_to_cart(self.client_user, menu_item_id=self.item.pk, modifier_ids=[], quantity=1)
        add_to_cart(self.client_user, menu_item_id=self.item.pk, modifier_ids=[mod_cheese.pk], quantity=2)

        delete_modifier(mod_cheese, actor=self.partner)
        lines = list(CartItem.objects.filter(cart__client=self.client_user))
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0].configuration_key, "")
        self.assertEqual(lines[0].quantity, 3)

    def test_a3_required_modifier_group_with_zero_available_options_blocks_ordering(self) -> None:
        group = create_modifier_group(
            self.item,
            actor=self.partner,
            name="Розмір",
            selection_type=ModifierSelectionType.SINGLE,
            is_required=True,
        )
        mod_30 = create_modifier(group, actor=self.partner, name="30 см", price_delta=Decimal("0.00"))
        self.assertTrue(self.item.is_orderable)

        toggle_modifier_availability(mod_30, actor=self.partner, is_available=False)
        self.item.refresh_from_db()
        self.assertFalse(self.item.is_orderable)

        with self.assertRaises(ValidationFailed):
            add_to_cart(self.client_user, menu_item_id=self.item.pk, modifier_ids=[], quantity=1)

    def test_a5_a10_guards_on_active_orders_deactivation_and_venue_coords(self) -> None:
        order = self._checkout_one_item()
        confirm_order(order.pk, self.partner)
        accept_order(order.pk, self.courier)

        with self.assertRaises(ValidationFailed):
            set_user_active(self.courier, is_active=False, actor=self.admin)
        with self.assertRaises(ValidationFailed):
            set_user_active(self.partner, is_active=False, actor=self.admin)
        with self.assertRaises(ValidationFailed):
            set_venue_active(self.venue, is_active=False, actor=self.admin)
        with self.assertRaises(ValidationFailed):
            update_venue_profile(
                self.venue,
                actor=self.partner,
                name=self.venue.name,
                category=self.category,
                description="",
                phone=self.venue.phone,
                address_text=self.venue.address_text,
                latitude=Decimal("50.460000"),
                longitude=Decimal("30.530000"),
            )

    def test_a6_admin_finance_summary_supports_single_day_filter(self) -> None:
        admin_http = Client()
        admin_http.force_login(self.admin)
        today = kyiv_now().date().isoformat()
        resp = admin_http.get(f"/admin/finance/summary/?date_from={today}&date_to={today}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["period_error"], "")
