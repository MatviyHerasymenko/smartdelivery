"""Functional, RBAC, selector, service, and HTTP tests for Stage 5 (`courier`)."""

from __future__ import annotations

import json
import re
import uuid
from collections import Counter
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import CourierProfile, CourierTransportType, User
from accounts.services import (
    register_client,
    register_courier,
    register_partner,
    verify_user,
)
from catalog.models import Venue, VenueCategory
from catalog.services import create_venue_for_partner
from core.exceptions import (
    CashLimitReached,
    CourierBusy,
    DomainError,
    InvalidTransition,
    ValidationFailed,
)
from core.geo import haversine_km
from core.models import PlatformSettings
from courier.selectors import (
    get_active_order,
    get_available_queue,
    get_courier_delivery_stats,
)
from courier.services import (
    accept_order,
    deliver_order,
    fail_delivery,
    pickup_order,
    refuse_order,
    set_courier_online_status,
)
from orders.constants import (
    OrderStatus,
    PaymentMethod,
    PaymentStatus,
    ReasonCode,
    Transition,
)
from orders.models import Order, OrderItem, OrderStatusTransition
from orders.services import confirm_order, mark_order_ready


def _create_courier_test_world(prefix: str = "cflow") -> dict[str, object]:
    """Create verified/unverified actors and two venues at distinct Kyiv coordinates."""
    admin = User.objects.create_superuser(
        email=f"{prefix}.admin@example.com",
        password="AdminPassword123!",
        full_name="Адмін Черги",
    )
    client_user = register_client(
        email=f"{prefix}.client@example.com",
        password="ClientPassword123!",
        full_name="Олена Клієнт",
        phone="+380501112233",
    )
    partner_1 = register_partner(
        email=f"{prefix}.partner1@example.com",
        password="PartnerPassword123!",
        full_name="Партнер Центр",
        phone="+380671112233",
    )
    partner_1 = verify_user(partner_1, actor=admin)

    partner_2 = register_partner(
        email=f"{prefix}.partner2@example.com",
        password="PartnerPassword123!",
        full_name="Партнер КПІ",
        phone="+380671112244",
    )
    partner_2 = verify_user(partner_2, actor=admin)

    category, _ = VenueCategory.objects.get_or_create(
        slug=f"{prefix}-restaurants",
        defaults={"name": f"Ресторани {prefix}"},
    )
    # Venue 1: Maidan Nezalezhnosti (50.450100, 30.523400)
    venue_1 = create_venue_for_partner(
        partner_1,
        {
            "category": category,
            "name": "Кафе Хрещатик",
            "phone": "+380671112233",
            "address_text": "м. Київ, Майдан Незалежності, 1",
            "latitude": Decimal("50.450100"),
            "longitude": Decimal("30.523400"),
        },
    )
    # Venue 2: KPI Campus (~4.4 km west: 50.449500, 30.461200)
    venue_2 = create_venue_for_partner(
        partner_2,
        {
            "category": category,
            "name": "Піца КПІ",
            "phone": "+380671112244",
            "address_text": "м. Київ, пр. Берестейський, 37",
            "latitude": Decimal("50.449500"),
            "longitude": Decimal("30.461200"),
        },
    )

    courier_1 = register_courier(
        email=f"{prefix}.courier1@example.com",
        password="CourierPassword123!",
        full_name="Андрій Кур'єр",
        phone="+380931112233",
        transport_type=CourierTransportType.BICYCLE,
    )
    courier_1 = verify_user(courier_1, actor=admin)

    courier_2 = register_courier(
        email=f"{prefix}.courier2@example.com",
        password="CourierPassword123!",
        full_name="Богдан Кур'єр",
        phone="+380931112244",
        transport_type=CourierTransportType.SCOOTER,
    )
    courier_2 = verify_user(courier_2, actor=admin)

    unverified_courier = register_courier(
        email=f"{prefix}.unverified@example.com",
        password="CourierPassword123!",
        full_name="Неверифікований Кур'єр",
        phone="+380931112255",
        transport_type=CourierTransportType.FOOT,
    )

    return {
        "admin": admin,
        "client": client_user,
        "partner_1": partner_1,
        "partner_2": partner_2,
        "venue_1": venue_1,
        "venue_2": venue_2,
        "courier_1": courier_1,
        "courier_2": courier_2,
        "unverified_courier": unverified_courier,
    }


def _create_confirmed_order(
    *,
    client: User,
    partner: User,
    venue: Venue,
    payment_method: str = PaymentMethod.CARD,
    confirmed_at=None,
    items_total: Decimal = Decimal("300.00"),
    distance_km: Decimal = Decimal("4.00"),
) -> Order:
    """Create a pending order and confirm it via FSM T1 so it enters the queue."""
    settings_obj = PlatformSettings.load()
    delivery_fee = (
        settings_obj.delivery_base_fee + settings_obj.delivery_fee_per_km * distance_km
    ).quantize(Decimal("0.01"))
    payment_status = (
        PaymentStatus.PAID
        if payment_method == PaymentMethod.CARD
        else PaymentStatus.PENDING
    )
    created_at = (confirmed_at - timedelta(minutes=1)) if confirmed_at else timezone.now()
    order = Order.objects.create(
        checkout_token=uuid.uuid4(),
        client=client,
        venue=venue,
        status=OrderStatus.PENDING_PARTNER,
        payment_method=payment_method,
        payment_status=payment_status,
        delivery_address_text="м. Київ, вул. Велика Васильківська, 25",
        delivery_lat=Decimal("50.439000"),
        delivery_lng=Decimal("30.517000"),
        contact_phone="+380501112233",
        customer_comment="Домофон 12",
        distance_km=distance_km,
        items_total=items_total,
        delivery_base_fee=settings_obj.delivery_base_fee,
        delivery_fee_per_km=settings_obj.delivery_fee_per_km,
        delivery_fee=delivery_fee,
        commission_percent=settings_obj.commission_percent,
        created_at=created_at,
    )
    OrderItem.objects.create(
        order=order,
        item_name="Піца Маргарита",
        base_price=items_total,
        modifiers_price=Decimal("0.00"),
        quantity=1,
    )
    confirm_order(order.pk, partner, now=confirmed_at)
    order.refresh_from_db()
    return order


class CourierServicesAndSelectorsTests(TestCase):
    """Service- and selector-level invariants for Stage 5."""

    def setUp(self) -> None:
        world = _create_courier_test_world("svc")
        self.admin: User = world["admin"]
        self.client_user: User = world["client"]
        self.partner_1: User = world["partner_1"]
        self.partner_2: User = world["partner_2"]
        self.venue_1: Venue = world["venue_1"]
        self.venue_2: Venue = world["venue_2"]
        self.courier_1: User = world["courier_1"]
        self.courier_2: User = world["courier_2"]
        self.unverified_courier: User = world["unverified_courier"]

    def test_online_offline_toggle_and_active_order_offline_block(self) -> None:
        order = _create_confirmed_order(
            client=self.client_user,
            partner=self.partner_1,
            venue=self.venue_1,
            payment_method=PaymentMethod.CARD,
        )

        # Starts offline -> cannot accept order
        profile = CourierProfile.objects.get(user=self.courier_1)
        self.assertFalse(profile.is_online)
        with self.assertRaises(ValidationFailed):
            accept_order(order.pk, self.courier_1)

        # Go online -> succeeds and timestamps online_changed_at
        profile = set_courier_online_status(self.courier_1, True)
        self.assertTrue(profile.is_online)
        self.assertIsNotNone(profile.online_changed_at)

        # Can go offline when idle
        profile = set_courier_online_status(self.courier_1, False)
        self.assertFalse(profile.is_online)

        # Go online again and accept order
        set_courier_online_status(self.courier_1, True)
        accept_order(order.pk, self.courier_1)

        # Cannot go offline while order is courier_assigned
        with self.assertRaises(CourierBusy):
            set_courier_online_status(self.courier_1, False)
        profile.refresh_from_db()
        self.assertTrue(profile.is_online)

        # Mark ready and pick up -> still cannot go offline while in_delivery
        mark_order_ready(order.pk, self.partner_1)
        pickup_order(order.pk, self.courier_1)
        with self.assertRaises(CourierBusy):
            set_courier_online_status(self.courier_1, False)

        # Deliver -> courier is free and can go offline
        deliver_order(order.pk, self.courier_1)
        profile = set_courier_online_status(self.courier_1, False)
        self.assertFalse(profile.is_online)

    def test_unverified_courier_cannot_see_queue_or_toggle_online(self) -> None:
        _create_confirmed_order(
            client=self.client_user,
            partner=self.partner_1,
            venue=self.venue_1,
        )
        unv_profile = CourierProfile.objects.select_related("user").get(
            user=self.unverified_courier
        )
        self.assertEqual(get_available_queue(unv_profile), [])

        with self.assertRaises(DomainError) as ctx:
            set_courier_online_status(self.unverified_courier, True)
        self.assertEqual(ctx.exception.http_status, 403)

    def test_queue_coordinates_compute_distance_sort_nearest_and_never_write_db(
        self,
    ) -> None:
        set_courier_online_status(self.courier_1, True)
        # Order 1 at Maidan (venue_1), Order 2 at KPI (venue_2)
        order_maidan = _create_confirmed_order(
            client=self.client_user,
            partner=self.partner_1,
            venue=self.venue_1,
        )
        order_kpi = _create_confirmed_order(
            client=self.client_user,
            partner=self.partner_2,
            venue=self.venue_2,
        )

        # Courier stands right next to KPI (50.450000, 30.462000)
        courier_lat = Decimal("50.450000")
        courier_lng = Decimal("30.462000")
        profile = CourierProfile.objects.select_related("user").get(user=self.courier_1)

        with CaptureQueriesContext(connection) as ctx:
            items = get_available_queue(
                profile,
                courier_lat=courier_lat,
                courier_lng=courier_lng,
            )

        # Must execute ZERO write queries (coordinates are strictly ephemeral, never saved)
        write_sql = [
            q["sql"]
            for q in ctx.captured_queries
            if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        ]
        self.assertEqual(write_sql, [], f"Unexpected DB writes in queue selector: {write_sql}")

        self.assertEqual(len(items), 2)
        # KPI venue is closer -> sorted first
        self.assertEqual(items[0].order.pk, order_kpi.pk)
        self.assertEqual(items[1].order.pk, order_maidan.pk)
        self.assertEqual(
            items[0].distance_to_venue_km,
            haversine_km(courier_lat, courier_lng, self.venue_2.latitude, self.venue_2.longitude),
        )
        self.assertEqual(
            items[1].distance_to_venue_km,
            haversine_km(courier_lat, courier_lng, self.venue_1.latitude, self.venue_1.longitude),
        )
        self.assertLess(items[0].distance_to_venue_km, items[1].distance_to_venue_km)

        # Unpaired or invalid coordinates raise ValidationFailed
        with self.assertRaises(ValidationFailed):
            get_available_queue(profile, courier_lat=courier_lat, courier_lng=None)
        with self.assertRaises(ValidationFailed):
            get_available_queue(profile, courier_lat=Decimal("95.0"), courier_lng=courier_lng)

    def test_queue_lazy_timeout_and_cash_limit_availability_flags(self) -> None:
        set_courier_online_status(self.courier_1, True)
        now = timezone.now()

        overdue_order = _create_confirmed_order(
            client=self.client_user,
            partner=self.partner_1,
            venue=self.venue_1,
            payment_method=PaymentMethod.CARD,
            confirmed_at=now - timedelta(minutes=35),
        )
        cash_order = _create_confirmed_order(
            client=self.client_user,
            partner=self.partner_1,
            venue=self.venue_1,
            payment_method=PaymentMethod.CASH,
            confirmed_at=now - timedelta(minutes=2),
        )
        card_order = _create_confirmed_order(
            client=self.client_user,
            partner=self.partner_1,
            venue=self.venue_1,
            payment_method=PaymentMethod.CARD,
            confirmed_at=now - timedelta(minutes=1),
        )

        profile = CourierProfile.objects.select_related("user").get(user=self.courier_1)
        cash_limit = PlatformSettings.load().courier_cash_limit

        with patch("orders.services._get_courier_cash_on_hand", return_value=cash_limit):
            items = get_available_queue(profile, now=now)

            # Overdue order was lazily expired via T8 and excluded from queue
            overdue_order.refresh_from_db()
            self.assertEqual(overdue_order.status, OrderStatus.CANCELLED)
            self.assertEqual(overdue_order.outcome_reason_code, ReasonCode.COURIER_TIMEOUT)
            self.assertEqual(overdue_order.payment_status, PaymentStatus.REFUNDED)

            by_id = {item.order.pk: item for item in items}
            self.assertNotIn(overdue_order.pk, by_id)
            self.assertFalse(by_id[cash_order.pk].is_cash_available)
            self.assertFalse(by_id[cash_order.pk].is_acceptable)
            self.assertTrue(by_id[card_order.pk].is_cash_available)
            self.assertTrue(by_id[card_order.pk].is_acceptable)

            # Attempting to accept cash order fails with CashLimitReached; card succeeds
            with self.assertRaises(CashLimitReached):
                accept_order(cash_order.pk, self.courier_1, now=now)

            accept_order(card_order.pk, self.courier_1, now=now)
            card_order.refresh_from_db()
            self.assertEqual(card_order.status, OrderStatus.COURIER_ASSIGNED)

    def test_t10_refuse_preserves_ready_at_and_logs_previous_courier(self) -> None:
        set_courier_online_status(self.courier_1, True)
        order = _create_confirmed_order(
            client=self.client_user,
            partner=self.partner_1,
            venue=self.venue_1,
        )
        original_confirmed_at = order.confirmed_at
        accept_order(order.pk, self.courier_1)
        ready_order = mark_order_ready(order.pk, self.partner_1)
        original_ready_at = ready_order.ready_at
        self.assertIsNotNone(original_ready_at)

        # Empty reason is rejected
        with self.assertRaises(ValidationFailed):
            refuse_order(order.pk, self.courier_1, "   ")

        log = refuse_order(order.pk, self.courier_1, "Пробив колесо")
        self.assertEqual(log.code, Transition.COURIER_RELEASE)
        self.assertEqual(log.reason_code, ReasonCode.COURIER_REFUSED)
        self.assertEqual(log.courier_id, self.courier_1.pk)

        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatus.PROCESSING)
        self.assertIsNone(order.courier_id)
        self.assertIsNone(order.courier_assigned_at)
        self.assertEqual(order.ready_at, original_ready_at)
        self.assertEqual(order.confirmed_at, original_confirmed_at)

        # Courier 1 no longer has an active order; Courier 2 can now pick it up immediately
        profile_1 = CourierProfile.objects.get(user=self.courier_1)
        self.assertIsNone(get_active_order(profile_1))

        set_courier_online_status(self.courier_2, True)
        accept_order(order.pk, self.courier_2)
        # Since ready_at was preserved, courier_2 can pick up right away!
        pickup_order(order.pk, self.courier_2)
        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatus.IN_DELIVERY)

    def test_t11_t13_t14_guards_and_delivery_stats_period_filtering(self) -> None:
        set_courier_online_status(self.courier_1, True)
        base_time = timezone.now() - timedelta(days=2)

        # Order 1: cash delivery (delivered 2 days ago)
        o_cash = _create_confirmed_order(
            client=self.client_user,
            partner=self.partner_1,
            venue=self.venue_1,
            payment_method=PaymentMethod.CASH,
            confirmed_at=base_time,
            items_total=Decimal("200.00"),
            distance_km=Decimal("2.00"),
        )
        accept_order(o_cash.pk, self.courier_1, now=base_time + timedelta(minutes=1))

        # T11 rejected before ready_at
        with self.assertRaises(InvalidTransition):
            pickup_order(o_cash.pk, self.courier_1, now=base_time + timedelta(minutes=2))

        mark_order_ready(o_cash.pk, self.partner_1, now=base_time + timedelta(minutes=3))
        pickup_order(o_cash.pk, self.courier_1, now=base_time + timedelta(minutes=4))

        # T13 cash requires cash_received=True
        with self.assertRaises(ValidationFailed):
            deliver_order(o_cash.pk, self.courier_1, cash_received=False)

        deliver_order(
            o_cash.pk,
            self.courier_1,
            cash_received=True,
            now=base_time + timedelta(minutes=20),
        )
        o_cash.refresh_from_db()
        self.assertEqual(o_cash.status, OrderStatus.DELIVERED)
        self.assertEqual(o_cash.payment_status, PaymentStatus.PAID)

        # Order 2: cash delivery failed today (T14)
        now = timezone.now()
        o_fail = _create_confirmed_order(
            client=self.client_user,
            partner=self.partner_1,
            venue=self.venue_1,
            payment_method=PaymentMethod.CASH,
            confirmed_at=now - timedelta(minutes=15),
            items_total=Decimal("150.00"),
            distance_km=Decimal("3.00"),
        )
        accept_order(o_fail.pk, self.courier_1, now=now - timedelta(minutes=12))
        mark_order_ready(o_fail.pk, self.partner_1, now=now - timedelta(minutes=10))
        pickup_order(o_fail.pk, self.courier_1, now=now - timedelta(minutes=8))

        # T14 requires valid reason_code and mandatory text for 'other'
        with self.assertRaises(ValidationFailed):
            fail_delivery(o_fail.pk, self.courier_1, reason_code="bad_code")
        with self.assertRaises(ValidationFailed):
            fail_delivery(o_fail.pk, self.courier_1, reason_code=ReasonCode.OTHER, reason_text="  ")

        fail_delivery(
            o_fail.pk,
            self.courier_1,
            reason_code=ReasonCode.OTHER,
            reason_text="Клієнт зачинив ворота й не бере слухавку",
            now=now - timedelta(minutes=1),
        )
        o_fail.refresh_from_db()
        self.assertEqual(o_fail.status, OrderStatus.DELIVERY_FAILED)
        self.assertEqual(o_fail.payment_status, PaymentStatus.UNPAID)

        profile_1 = CourierProfile.objects.get(user=self.courier_1)
        all_stats = get_courier_delivery_stats(profile_1)
        self.assertEqual(all_stats["delivered_count"], 1)
        self.assertEqual(all_stats["failed_count"], 1)
        self.assertEqual(all_stats["total_completed"], 2)
        self.assertEqual(
            all_stats["earnings_total"],
            o_cash.delivery_fee + o_fail.delivery_fee,
        )
        # Only delivered cash order counts as collected cash
        self.assertEqual(all_stats["cash_collected_total"], o_cash.total)

        # Period filter covering only today includes o_fail only
        recent_stats = get_courier_delivery_stats(
            profile_1,
            date_from=now - timedelta(hours=1),
            date_to=now + timedelta(hours=1),
        )
        self.assertEqual(recent_stats["delivered_count"], 0)
        self.assertEqual(recent_stats["failed_count"], 1)
        self.assertEqual(recent_stats["earnings_total"], o_fail.delivery_fee)
        self.assertEqual(recent_stats["cash_collected_total"], Decimal("0.00"))


class CourierHttpAndIsolationTests(TestCase):
    """HTTP, CSRF, RBAC, polling, and cross-courier isolation tests."""

    def setUp(self) -> None:
        world = _create_courier_test_world("chttp")
        self.admin: User = world["admin"]
        self.client_user: User = world["client"]
        self.partner_1: User = world["partner_1"]
        self.venue_1: Venue = world["venue_1"]
        self.courier_1: User = world["courier_1"]
        self.courier_2: User = world["courier_2"]
        self.unverified_courier: User = world["unverified_courier"]

    def test_rbac_and_verification_gates_on_html_and_polling_endpoints(self) -> None:
        queue_url = reverse("courier:queue")
        queue_poll_url = reverse("courier:queue_poll")
        active_url = reverse("courier:active_order")
        active_poll_url = reverse("courier:active_order_poll")

        # Anonymous: HTML redirects to login, polling returns 401 JSON even without XHR header
        self.assertEqual(self.client.get(queue_url).status_code, 302)
        self.assertEqual(self.client.get(active_url).status_code, 302)
        for poll_url in (queue_poll_url, active_poll_url):
            resp = self.client.get(poll_url)
            self.assertEqual(resp.status_code, 401)
            self.assertEqual(resp.json()["error"]["code"], "authentication_required")

        # Client, Partner, and Admin get 403 on HTML & both polling endpoints
        for user in (self.client_user, self.partner_1, self.admin):
            self.client.force_login(user)
            self.assertEqual(self.client.get(queue_url).status_code, 403)
            self.assertEqual(self.client.get(active_url).status_code, 403)
            for poll_url in (queue_poll_url, active_poll_url):
                r_poll = self.client.get(poll_url)
                self.assertEqual(r_poll.status_code, 403)
                self.assertEqual(r_poll.json()["error"]["code"], "forbidden")

        # Unverified courier redirected on HTML, 403 verification_required on both polling endpoints
        self.client.force_login(self.unverified_courier)
        self.assertRedirects(
            self.client.get(queue_url),
            reverse("accounts:pending_verification"),
        )
        self.assertRedirects(
            self.client.get(active_url),
            reverse("accounts:pending_verification"),
        )
        for poll_url in (queue_poll_url, active_poll_url):
            r_unv = self.client.get(poll_url)
            self.assertEqual(r_unv.status_code, 403)
            self.assertEqual(r_unv.json()["error"]["code"], "verification_required")

    def test_full_courier_http_csrf_ajax_flow_and_foreign_courier_403(self) -> None:
        order = _create_confirmed_order(
            client=self.client_user,
            partner=self.partner_1,
            venue=self.venue_1,
            payment_method=PaymentMethod.CASH,
        )

        http_1 = Client(enforce_csrf_checks=True)
        http_1.force_login(self.courier_1)

        # 1. GET queue page -> 200, no duplicate HTML IDs
        r_queue = http_1.get(reverse("courier:queue"))
        self.assertEqual(r_queue.status_code, 200)
        html_q = r_queue.content.decode()
        dup_q = {
            k: v for k, v in Counter(re.findall(r'\bid="([^"]+)"', html_q)).items() if v > 1
        }
        self.assertEqual(dup_q, {})
        csrf_1 = http_1.cookies["csrftoken"].value

        # 2. Poll queue with coordinates -> returns distance_to_venue_km and writes nothing
        with CaptureQueriesContext(connection) as qctx:
            r_poll = http_1.get(
                reverse("courier:queue_poll") + "?lat=50.451000&lng=30.520000"
            )
        self.assertEqual(r_poll.status_code, 200)
        write_sql = [
            q["sql"]
            for q in qctx.captured_queries
            if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        ]
        self.assertEqual(write_sql, [])
        pdata = r_poll.json()["data"]
        self.assertFalse(pdata["is_online"])
        self.assertEqual(pdata["count"], 1)
        self.assertIsNotNone(pdata["orders"][0]["distance_to_venue_km"])
        self.assertFalse(pdata["orders"][0]["is_acceptable"])

        # Invalid coordinates -> 400 JSON
        r_bad_coords = http_1.get(reverse("courier:queue_poll") + "?lat=50.45")
        self.assertEqual(r_bad_coords.status_code, 400)
        self.assertEqual(r_bad_coords.json()["error"]["code"], "validation_failed")

        # 3. Toggle online via AJAX POST
        r_online = http_1.post(
            reverse("courier:toggle_online"),
            data=json.dumps({"is_online": True}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf_1,
        )
        self.assertEqual(r_online.status_code, 200)
        self.assertTrue(r_online.json()["data"]["is_online"])

        # 4. Accept order via AJAX POST
        r_accept = http_1.post(
            reverse("courier:accept_order", args=[order.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf_1,
        )
        self.assertEqual(r_accept.status_code, 200)
        self.assertEqual(r_accept.json()["data"]["redirect_url"], reverse("courier:active_order"))

        # 5. Trying to go offline while having active order -> 409 JSON
        r_offline_blocked = http_1.post(
            reverse("courier:toggle_online"),
            data=json.dumps({"is_online": False}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf_1,
        )
        self.assertEqual(r_offline_blocked.status_code, 409)
        self.assertEqual(r_offline_blocked.json()["error"]["code"], "courier_busy")

        # 6. GET active order page -> 200, no duplicate HTML IDs, pickup disabled
        r_active = http_1.get(reverse("courier:active_order"))
        self.assertEqual(r_active.status_code, 200)
        html_a = r_active.content.decode()
        dup_a = {
            k: v for k, v in Counter(re.findall(r'\bid="([^"]+)"', html_a)).items() if v > 1
        }
        self.assertEqual(dup_a, {})
        self.assertContains(r_active, f"Замовлення №{order.pk}")
        self.assertContains(r_active, "Баланс:")
        self.assertContains(r_active, "Готівка на руках:")
        self.assertContains(r_active, "Доставок сьогодні:")
        self.assertContains(r_active, reverse("finance:courier_summary"))

        # 7. Active poll before ready_at -> can_pickup=False; pickup POST -> 409
        r_ap1 = http_1.get(reverse("courier:active_order_poll"))
        self.assertEqual(r_ap1.status_code, 200)
        self.assertFalse(r_ap1.json()["data"]["order"]["can_pickup"])

        r_pick_early = http_1.post(
            reverse("courier:pickup_order", args=[order.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf_1,
        )
        self.assertEqual(r_pick_early.status_code, 409)

        # 8. Partner marks ready -> active poll shows can_pickup=True
        mark_order_ready(order.pk, self.partner_1)
        r_ap2 = http_1.get(reverse("courier:active_order_poll"))
        self.assertTrue(r_ap2.json()["data"]["order"]["can_pickup"])
        self.assertEqual(r_ap2.json()["data"]["order"]["ready_label"], "Готове до видачі")

        # 9. Foreign courier 2 gets 403 on every mutation of courier 1's order (HTML & AJAX)
        set_courier_online_status(self.courier_2, True)
        http_2 = Client()
        http_2.force_login(self.courier_2)
        foreign_endpoints = [
            (reverse("courier:refuse_order", args=[order.pk]), {"reason_text": "Чуже"}),
            (reverse("courier:pickup_order", args=[order.pk]), {}),
            (reverse("courier:deliver_order", args=[order.pk]), {"cash_received": True}),
            (
                reverse("courier:fail_delivery", args=[order.pk]),
                {"reason_code": ReasonCode.CLIENT_UNREACHABLE, "reason_text": ""},
            ),
        ]
        for url, payload in foreign_endpoints:
            with self.subTest(foreign_url=url):
                r_html = http_2.post(url, data=payload)
                self.assertEqual(r_html.status_code, 403)
                r_ajax = http_2.post(
                    url,
                    data=json.dumps(payload),
                    content_type="application/json",
                    HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                )
                self.assertEqual(r_ajax.status_code, 403)
                self.assertEqual(r_ajax.json()["error"]["code"], "forbidden")

        # 10. Courier 1 picks up -> in_delivery
        r_pickup = http_1.post(
            reverse("courier:pickup_order", args=[order.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf_1,
        )
        self.assertEqual(r_pickup.status_code, 200)
        self.assertEqual(r_pickup.json()["data"]["order_status"], OrderStatus.IN_DELIVERY)

        # 11. Deliver cash order without confirmation -> 400 validation_failed
        r_del_no_cash = http_1.post(
            reverse("courier:deliver_order", args=[order.pk]),
            data=json.dumps({"cash_received": False}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf_1,
        )
        self.assertEqual(r_del_no_cash.status_code, 400)
        self.assertEqual(r_del_no_cash.json()["error"]["code"], "validation_failed")

        # 12. Deliver cash order with confirmation and valid client delivery PIN -> 200
        r_del_ok = http_1.post(
            reverse("courier:deliver_order", args=[order.pk]),
            data=json.dumps({"cash_received": True, "delivery_pin": order.delivery_pin}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf_1,
        )
        self.assertEqual(r_del_ok.status_code, 200)
        self.assertEqual(r_del_ok.json()["data"]["order_status"], OrderStatus.DELIVERED)
        self.assertEqual(r_del_ok.json()["data"]["redirect_url"], reverse("courier:queue"))

        # Active poll now shows has_active_order=False
        r_ap3 = http_1.get(reverse("courier:active_order_poll"))
        self.assertFalse(r_ap3.json()["data"]["has_active_order"])

    def test_http_refuse_t10_and_fail_delivery_t14_endpoints(self) -> None:
        order = _create_confirmed_order(
            client=self.client_user,
            partner=self.partner_1,
            venue=self.venue_1,
            payment_method=PaymentMethod.CASH,
        )
        set_courier_online_status(self.courier_1, True)
        set_courier_online_status(self.courier_2, True)

        http_1 = Client(enforce_csrf_checks=True)
        http_1.force_login(self.courier_1)
        http_1.get(reverse("courier:queue"))
        csrf_1 = http_1.cookies["csrftoken"].value

        # Accept & mark ready
        r_acc = http_1.post(
            reverse("courier:accept_order", args=[order.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf_1,
        )
        self.assertEqual(r_acc.status_code, 200)
        mark_order_ready(order.pk, self.partner_1)

        # Refuse (T10) without reason -> 400 validation_failed
        r_ref_bad = http_1.post(
            reverse("courier:refuse_order", args=[order.pk]),
            data=json.dumps({"reason_text": "   "}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf_1,
        )
        self.assertEqual(r_ref_bad.status_code, 400)
        self.assertEqual(r_ref_bad.json()["error"]["code"], "validation_failed")

        # Refuse (T10) with reason -> 200, order back in processing with ready_at preserved
        r_ref_ok = http_1.post(
            reverse("courier:refuse_order", args=[order.pk]),
            data=json.dumps({"reason_text": "Пробив колесо"}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf_1,
        )
        self.assertEqual(r_ref_ok.status_code, 200)
        self.assertEqual(r_ref_ok.json()["data"]["order_status"], OrderStatus.PROCESSING)
        self.assertEqual(r_ref_ok.json()["data"]["redirect_url"], reverse("courier:queue"))
        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatus.PROCESSING)
        self.assertIsNotNone(order.ready_at)

        # Courier 2 accepts, picks up immediately (ready_at preserved), then fails delivery (T14)
        http_2 = Client(enforce_csrf_checks=True)
        http_2.force_login(self.courier_2)
        http_2.get(reverse("courier:queue"))
        csrf_2 = http_2.cookies["csrftoken"].value

        self.assertEqual(
            http_2.post(
                reverse("courier:accept_order", args=[order.pk]),
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                HTTP_X_CSRFTOKEN=csrf_2,
            ).status_code,
            200,
        )
        self.assertEqual(
            http_2.post(
                reverse("courier:pickup_order", args=[order.pk]),
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                HTTP_X_CSRFTOKEN=csrf_2,
            ).status_code,
            200,
        )

        # Fail (T14) with reason_code='other' and blank text -> 400
        r_fail_bad = http_2.post(
            reverse("courier:fail_delivery", args=[order.pk]),
            data=json.dumps({"reason_code": ReasonCode.OTHER, "reason_text": "  "}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf_2,
        )
        self.assertEqual(r_fail_bad.status_code, 400)
        self.assertEqual(r_fail_bad.json()["error"]["code"], "validation_failed")

        # Fail (T14) with valid reason_code='other' + comment -> 200
        r_fail_ok = http_2.post(
            reverse("courier:fail_delivery", args=[order.pk]),
            data=json.dumps(
                {
                    "reason_code": ReasonCode.OTHER,
                    "reason_text": "Клієнт не вийшов на зв'язок протягом 15 хвилин",
                }
            ),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf_2,
        )
        self.assertEqual(r_fail_ok.status_code, 200)
        self.assertEqual(r_fail_ok.json()["data"]["order_status"], OrderStatus.DELIVERY_FAILED)
        self.assertEqual(r_fail_ok.json()["data"]["redirect_url"], reverse("courier:queue"))
        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatus.DELIVERY_FAILED)
        self.assertEqual(order.payment_status, PaymentStatus.UNPAID)
