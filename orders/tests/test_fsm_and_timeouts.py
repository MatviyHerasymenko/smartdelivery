"""Comprehensive PostgreSQL test suite for Stage 4: FSM (15 transitions),
ready_at, timeouts (command + skip_locked + lazy checks), partner dashboard,
client tracking/polling endpoints, and static AST architectural guard.
"""

from __future__ import annotations

import ast
import io
import json
import re
import threading
import uuid
from collections import Counter
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.core.management import call_command
from django.db import IntegrityError, close_old_connections, connection, transaction
from django.test import Client, TestCase, TransactionTestCase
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
    OrderUnavailable,
    ValidationFailed,
)
from core.models import PlatformSettings
from orders.constants import (
    VALID_TRANSITION_TUPLES,
    ActorRole,
    OrderStatus,
    PaymentMethod,
    PaymentStatus,
    ReasonCode,
    Transition,
)
from orders.models import Order, OrderItem, OrderStatusTransition
from orders.services import (
    TRANSITIONS,
    admin_cancel_order,
    admin_remove_courier,
    apply_transition,
    assign_courier_atomic,
    cancel_order_by_client,
    cancel_order_by_partner,
    complete_order_delivery,
    confirm_order,
    expire_order_if_overdue,
    fail_order_delivery,
    mark_order_picked_up,
    mark_order_ready,
    process_all_overdue_orders,
    reject_order,
    release_courier,
)


def _create_base_actors(prefix: str = "fsm") -> dict[str, object]:
    """Provision admin, 2 clients, 2 verified partners with venues, and 2 online couriers."""
    ps = PlatformSettings.load()
    ps.commission_percent = Decimal("15.00")
    ps.delivery_base_fee = Decimal("40.00")
    ps.delivery_fee_per_km = Decimal("10.00")
    ps.max_delivery_distance_km = Decimal("15.00")
    ps.partner_confirm_timeout_min = 10
    ps.courier_search_timeout_min = 30
    ps.courier_cash_limit = Decimal("2000.00")
    ps.save()

    admin = User.objects.create_superuser(
        email=f"{prefix}.admin@example.com",
        password="AdminPassword123!",
        full_name="Адміністратор FSM",
    )
    client_1 = register_client(
        email=f"{prefix}.client1@example.com",
        password="ClientPassword123!",
        full_name="Олена Клієнт",
        phone="+380501112233",
    )
    client_2 = register_client(
        email=f"{prefix}.client2@example.com",
        password="ClientPassword123!",
        full_name="Ігор Інший",
        phone="+380501112244",
    )

    category, _ = VenueCategory.objects.get_or_create(
        slug=f"{prefix}-pizza",
        defaults={"name": f"Піцерії {prefix}", "sort_order": 1, "is_active": True},
    )

    partner_1 = register_partner(
        email=f"{prefix}.partner1@example.com",
        password="PartnerPassword123!",
        full_name="Власник Піци",
        phone="+380671112233",
    )
    partner_1 = verify_user(partner_1, actor=admin)
    venue_1 = create_venue_for_partner(
        partner_1,
        {
            "category": category,
            "name": "Піцерія Неаполь",
            "description": "Смачна піца",
            "phone": "+380671112233",
            "address_text": "м. Київ, вул. Хрещатик, 1",
            "latitude": Decimal("50.450100"),
            "longitude": Decimal("30.523400"),
        },
    )

    partner_2 = register_partner(
        email=f"{prefix}.partner2@example.com",
        password="PartnerPassword123!",
        full_name="Власник Суші",
        phone="+380671112244",
    )
    partner_2 = verify_user(partner_2, actor=admin)
    venue_2 = create_venue_for_partner(
        partner_2,
        {
            "category": category,
            "name": "Суші Бар",
            "description": "Свіжі роли",
            "phone": "+380671112244",
            "address_text": "м. Київ, вул. Саксаганського, 10",
            "latitude": Decimal("50.440100"),
            "longitude": Decimal("30.513400"),
        },
    )

    courier_1 = register_courier(
        email=f"{prefix}.courier1@example.com",
        password="CourierPassword123!",
        full_name="Максим Кур'єр",
        phone="+380931112233",
        transport_type=CourierTransportType.BICYCLE,
    )
    courier_1 = verify_user(courier_1, actor=admin)
    CourierProfile.objects.filter(user=courier_1).update(is_online=True)

    courier_2 = register_courier(
        email=f"{prefix}.courier2@example.com",
        password="CourierPassword123!",
        full_name="Тарас Кур'єр",
        phone="+380931112244",
        transport_type=CourierTransportType.SCOOTER,
    )
    courier_2 = verify_user(courier_2, actor=admin)
    CourierProfile.objects.filter(user=courier_2).update(is_online=True)

    return {
        "admin": admin,
        "client_1": client_1,
        "client_2": client_2,
        "partner_1": partner_1,
        "partner_2": partner_2,
        "venue_1": venue_1,
        "venue_2": venue_2,
        "courier_1": courier_1,
        "courier_2": courier_2,
    }


def _make_order_direct(
    *,
    client: User,
    venue: Venue,
    payment_method: str = PaymentMethod.CARD,
    created_at=None,
) -> Order:
    """Create a single pending_partner Order (optionally with an explicit created_at)."""
    payment_status = (
        PaymentStatus.PAID
        if payment_method == PaymentMethod.CARD
        else PaymentStatus.PENDING
    )
    kwargs = {
        "checkout_token": uuid.uuid4(),
        "client": client,
        "venue": venue,
        "status": OrderStatus.PENDING_PARTNER,
        "payment_method": payment_method,
        "payment_status": payment_status,
        "delivery_address_text": "м. Київ, вул. Янгеля, 5",
        "delivery_lat": Decimal("50.449600"),
        "delivery_lng": Decimal("30.461700"),
        "contact_phone": "+380501112233",
        "customer_comment": "Без цибулі",
        "distance_km": Decimal("4.00"),
        "items_total": Decimal("500.00"),
        "delivery_base_fee": Decimal("40.00"),
        "delivery_fee_per_km": Decimal("10.00"),
        "delivery_fee": Decimal("80.00"),
        "commission_percent": Decimal("15.00"),
    }
    if created_at is not None:
        kwargs["created_at"] = created_at
    order = Order.objects.create(**kwargs)
    OrderItem.objects.create(
        order=order,
        item_name="Піца Маргарита",
        base_price=Decimal("250.00"),
        modifiers_price=Decimal("0.00"),
        quantity=2,
    )
    order.refresh_from_db()
    return order


class FSMTransitionsMatrixTests(TestCase):
    """Full positive matrix (T1–T15), negative matrix, ready_at, and DB guards."""

    @classmethod
    def setUpTestData(cls) -> None:
        actors = _create_base_actors("matrix")
        cls.admin: User = actors["admin"]
        cls.client_1: User = actors["client_1"]
        cls.client_2: User = actors["client_2"]
        cls.partner_1: User = actors["partner_1"]
        cls.partner_2: User = actors["partner_2"]
        cls.venue_1: Venue = actors["venue_1"]
        cls.venue_2: Venue = actors["venue_2"]
        cls.courier_1: User = actors["courier_1"]
        cls.courier_2: User = actors["courier_2"]

    def _new_order(self, payment_method: str = PaymentMethod.CARD, created_at=None) -> Order:
        return _make_order_direct(
            client=self.client_1,
            venue=self.venue_1,
            payment_method=payment_method,
            created_at=created_at,
        )

    def test_transitions_table_has_exactly_15_rules_matching_db_tuples(self) -> None:
        self.assertEqual(len(TRANSITIONS), 15)
        self.assertEqual(set(TRANSITIONS.keys()), set(range(1, 16)))
        from_specs = {
            (spec.code, spec.from_status, spec.to_status, role)
            for spec in TRANSITIONS.values()
            for role in spec.allowed_roles
        }
        self.assertEqual(from_specs, set(VALID_TRANSITION_TUPLES))

    def test_t1_t6_ready_t11_t13_full_happy_path_card_and_cash(self) -> None:
        for method in (PaymentMethod.CARD, PaymentMethod.CASH):
            with self.subTest(payment_method=method):
                order = self._new_order(payment_method=method)

                # T1: partner confirms
                t1 = confirm_order(order.pk, self.partner_1)
                order.refresh_from_db()
                self.assertEqual(t1.code, Transition.PARTNER_CONFIRM)
                self.assertEqual(t1.actor, self.partner_1)
                self.assertEqual(t1.actor_role, ActorRole.PARTNER)
                self.assertEqual(order.status, OrderStatus.PROCESSING)
                self.assertIsNotNone(order.confirmed_at)

                # T6: courier accepts atomically
                t6 = assign_courier_atomic(order.pk, self.courier_1)
                order.refresh_from_db()
                self.assertEqual(t6.code, Transition.COURIER_ACCEPT)
                self.assertEqual(t6.courier_id, self.courier_1.pk)
                self.assertEqual(order.status, OrderStatus.COURIER_ASSIGNED)
                self.assertEqual(order.courier_id, self.courier_1.pk)
                self.assertIsNotNone(order.courier_assigned_at)

                # T11 before ready_at must fail
                with self.assertRaises(InvalidTransition):
                    mark_order_picked_up(order.pk, self.courier_1)

                # ready_at mark (no status change, no transition log)
                log_count_before = OrderStatusTransition.objects.filter(order=order).count()
                mark_order_ready(order.pk, self.partner_1)
                order.refresh_from_db()
                self.assertEqual(order.status, OrderStatus.COURIER_ASSIGNED)
                self.assertIsNotNone(order.ready_at)
                self.assertEqual(
                    OrderStatusTransition.objects.filter(order=order).count(),
                    log_count_before,
                )

                # T11: courier picks up
                t11 = mark_order_picked_up(order.pk, self.courier_1)
                order.refresh_from_db()
                self.assertEqual(t11.code, Transition.COURIER_PICKUP)
                self.assertEqual(t11.courier_id, self.courier_1.pk)
                self.assertEqual(order.status, OrderStatus.IN_DELIVERY)
                self.assertIsNotNone(order.picked_up_at)

                # T13: cash requires cash_received=True
                if method == PaymentMethod.CASH:
                    with self.assertRaises(ValidationFailed):
                        complete_order_delivery(order.pk, self.courier_1, cash_received=False)

                with mock.patch("orders.services._on_order_settled") as settled_mock:
                    t13 = complete_order_delivery(
                        order.pk,
                        self.courier_1,
                        cash_received=(method == PaymentMethod.CASH),
                    )
                    settled_mock.assert_called_once()
                    settled_order, settled_actor = settled_mock.call_args.args
                    self.assertEqual(settled_order.pk, order.pk)
                    self.assertEqual(settled_actor.pk, self.courier_1.pk)

                order.refresh_from_db()
                self.assertEqual(t13.code, Transition.COURIER_DELIVER)
                self.assertEqual(t13.courier_id, self.courier_1.pk)
                self.assertEqual(order.status, OrderStatus.DELIVERED)
                self.assertEqual(order.payment_status, PaymentStatus.PAID)
                self.assertEqual(order.courier_id, self.courier_1.pk)
                self.assertIsNotNone(order.closed_at)
                self.assertEqual(order.closed_by_role, ActorRole.COURIER)
                self.assertEqual(order.closed_by_id, self.courier_1.pk)

    def test_t2_partner_reject_card_and_cash(self) -> None:
        for method, expected_ps in (
            (PaymentMethod.CARD, PaymentStatus.REFUNDED),
            (PaymentMethod.CASH, PaymentStatus.PENDING),
        ):
            order = self._new_order(payment_method=method)
            with self.assertRaises(ValidationFailed):
                reject_order(order.pk, self.partner_1, "   ")

            t2 = reject_order(order.pk, self.partner_1, "Закінчилось тісто")
            order.refresh_from_db()
            self.assertEqual(t2.code, Transition.PARTNER_REJECT)
            self.assertEqual(t2.reason_code, ReasonCode.PARTNER_REJECTED)
            self.assertEqual(order.status, OrderStatus.CANCELLED)
            self.assertEqual(order.payment_status, expected_ps)
            self.assertEqual(order.outcome_reason_code, ReasonCode.PARTNER_REJECTED)
            self.assertEqual(order.outcome_reason_text, "Закінчилось тісто")
            self.assertEqual(order.closed_by_role, ActorRole.PARTNER)

    def test_t3_client_cancel_allowed_before_t1_and_blocked_after_t1(self) -> None:
        order = self._new_order(payment_method=PaymentMethod.CARD)
        t3 = cancel_order_by_client(order.pk, self.client_1, reason_text="")
        order.refresh_from_db()
        self.assertEqual(t3.code, Transition.CLIENT_CANCEL)
        self.assertEqual(order.status, OrderStatus.CANCELLED)
        self.assertEqual(order.payment_status, PaymentStatus.REFUNDED)
        self.assertEqual(order.outcome_reason_code, ReasonCode.CLIENT_CANCELLED)
        self.assertEqual(order.closed_by_id, self.client_1.pk)

        # After T1 client cannot cancel
        confirmed = self._new_order(payment_method=PaymentMethod.CASH)
        confirm_order(confirmed.pk, self.partner_1)
        with self.assertRaises(InvalidTransition):
            cancel_order_by_client(confirmed.pk, self.client_1, "Передумав")
        confirmed.refresh_from_db()
        self.assertEqual(confirmed.status, OrderStatus.PROCESSING)

    def test_t4_partner_timeout_and_t8_courier_search_timeout(self) -> None:
        now = timezone.now()
        old_pending = self._new_order(
            payment_method=PaymentMethod.CARD,
            created_at=now - timedelta(minutes=11),
        )
        t4 = expire_order_if_overdue(old_pending.pk, now=now)
        self.assertIsNotNone(t4)
        old_pending.refresh_from_db()
        self.assertEqual(t4.code, Transition.PARTNER_TIMEOUT)
        self.assertEqual(t4.actor_role, ActorRole.SYSTEM)
        self.assertIsNone(t4.actor)
        self.assertEqual(old_pending.status, OrderStatus.CANCELLED)
        self.assertIsNone(old_pending.closed_by)
        self.assertEqual(old_pending.closed_by_role, ActorRole.SYSTEM)
        self.assertEqual(old_pending.outcome_reason_code, ReasonCode.PARTNER_TIMEOUT)
        self.assertEqual(old_pending.payment_status, PaymentStatus.REFUNDED)

        # T8: processing without courier past 30 min from confirmed_at
        proc = self._new_order(payment_method=PaymentMethod.CARD)
        confirm_order(proc.pk, self.partner_1, now=now - timedelta(minutes=31))
        t8 = expire_order_if_overdue(proc.pk, now=now)
        self.assertIsNotNone(t8)
        proc.refresh_from_db()
        self.assertEqual(t8.code, Transition.COURIER_SEARCH_TIMEOUT)
        self.assertIsNone(t8.actor)
        self.assertEqual(proc.status, OrderStatus.CANCELLED)
        self.assertEqual(proc.outcome_reason_code, ReasonCode.COURIER_TIMEOUT)
        self.assertEqual(proc.payment_status, PaymentStatus.REFUNDED)

    def test_t5_t9_t12_t15_admin_cancellations_and_t15_clears_courier_fields(self) -> None:
        # T5: pending_partner -> cancelled
        o5 = self._new_order(payment_method=PaymentMethod.CARD)
        with self.assertRaises(ValidationFailed):
            admin_cancel_order(o5.pk, self.admin, "")
        t5 = admin_cancel_order(o5.pk, self.admin, "Скасування адміном (очікує)")
        o5.refresh_from_db()
        self.assertEqual(t5.code, Transition.ADMIN_CANCEL_PENDING)
        self.assertEqual(o5.status, OrderStatus.CANCELLED)
        self.assertEqual(o5.payment_status, PaymentStatus.REFUNDED)

        # T9: processing -> cancelled
        o9 = self._new_order(payment_method=PaymentMethod.CASH)
        confirm_order(o9.pk, self.partner_1)
        t9 = admin_cancel_order(o9.pk, self.admin, "Скасування адміном (обробка)")
        o9.refresh_from_db()
        self.assertEqual(t9.code, Transition.ADMIN_CANCEL_PROCESSING)
        self.assertEqual(o9.status, OrderStatus.CANCELLED)
        self.assertEqual(o9.payment_status, PaymentStatus.PENDING)

        # T12 (admin): courier_assigned -> cancelled
        o12 = self._new_order(payment_method=PaymentMethod.CARD)
        confirm_order(o12.pk, self.partner_1)
        assign_courier_atomic(o12.pk, self.courier_1)
        t12 = admin_cancel_order(o12.pk, self.admin, "Форс-мажор у закладі")
        o12.refresh_from_db()
        self.assertEqual(t12.code, Transition.CANCEL_BEFORE_PICKUP)
        self.assertEqual(t12.courier_id, self.courier_1.pk)
        self.assertEqual(o12.status, OrderStatus.CANCELLED)
        self.assertIsNone(o12.courier_id)
        self.assertIsNone(o12.courier_assigned_at)
        self.assertEqual(o12.payment_status, PaymentStatus.REFUNDED)

        # T15: in_delivery -> cancelled (clears BOTH courier_id and courier_assigned_at, NO settlement!)
        o15 = self._new_order(payment_method=PaymentMethod.CARD)
        confirm_order(o15.pk, self.partner_1)
        assign_courier_atomic(o15.pk, self.courier_1)
        mark_order_ready(o15.pk, self.partner_1)
        mark_order_picked_up(o15.pk, self.courier_1)

        with mock.patch("orders.services._on_order_settled") as settled_mock:
            t15 = admin_cancel_order(o15.pk, self.admin, "ДТП з кур'єром")
            settled_mock.assert_not_called()

        o15.refresh_from_db()
        self.assertEqual(t15.code, Transition.ADMIN_CANCEL_IN_DELIVERY)
        self.assertEqual(t15.courier_id, self.courier_1.pk)
        self.assertEqual(o15.status, OrderStatus.CANCELLED)
        self.assertIsNone(o15.courier_id)
        self.assertIsNone(o15.courier_assigned_at)
        self.assertEqual(o15.payment_status, PaymentStatus.REFUNDED)
        self.assertEqual(o15.outcome_reason_code, ReasonCode.ADMIN_CANCELLED)

    def test_t7_and_t12_partner_cancellations(self) -> None:
        # T7: processing -> cancelled
        o7 = self._new_order(payment_method=PaymentMethod.CARD)
        confirm_order(o7.pk, self.partner_1)
        with self.assertRaises(ValidationFailed):
            cancel_order_by_partner(o7.pk, self.partner_1, "  ")
        t7 = cancel_order_by_partner(o7.pk, self.partner_1, "Вимкнули світло")
        o7.refresh_from_db()
        self.assertEqual(t7.code, Transition.PARTNER_CANCEL_PROCESSING)
        self.assertEqual(o7.status, OrderStatus.CANCELLED)
        self.assertEqual(o7.outcome_reason_code, ReasonCode.PARTNER_CANCELLED)
        self.assertEqual(o7.payment_status, PaymentStatus.REFUNDED)

        # T12 (partner): courier_assigned -> cancelled frees courier
        o12 = self._new_order(payment_method=PaymentMethod.CARD)
        confirm_order(o12.pk, self.partner_1)
        assign_courier_atomic(o12.pk, self.courier_1)
        t12 = cancel_order_by_partner(o12.pk, self.partner_1, "Поломка печі")
        o12.refresh_from_db()
        self.assertEqual(t12.code, Transition.CANCEL_BEFORE_PICKUP)
        self.assertEqual(t12.courier_id, self.courier_1.pk)
        self.assertEqual(o12.status, OrderStatus.CANCELLED)
        self.assertIsNone(o12.courier_id)
        self.assertIsNone(o12.courier_assigned_at)

        # Partner cannot cancel once in_delivery
        o_in_del = self._new_order(payment_method=PaymentMethod.CARD)
        confirm_order(o_in_del.pk, self.partner_1)
        assign_courier_atomic(o_in_del.pk, self.courier_1)
        mark_order_ready(o_in_del.pk, self.partner_1)
        mark_order_picked_up(o_in_del.pk, self.courier_1)
        with self.assertRaises(InvalidTransition):
            cancel_order_by_partner(o_in_del.pk, self.partner_1, "Пізно")

    def test_t10_release_courier_preserves_ready_at_and_logs_previous_courier(self) -> None:
        # Courier refuses (T10 by courier)
        order = self._new_order()
        confirm_order(order.pk, self.partner_1)
        order.refresh_from_db()
        orig_confirmed = order.confirmed_at

        assign_courier_atomic(order.pk, self.courier_1)
        mark_order_ready(order.pk, self.partner_1)
        order.refresh_from_db()
        orig_ready = order.ready_at

        with self.assertRaises(ValidationFailed):
            release_courier(order.pk, self.courier_1, "")

        t10_c = release_courier(order.pk, self.courier_1, "Пробив колесо")
        order.refresh_from_db()
        self.assertEqual(t10_c.code, Transition.COURIER_RELEASE)
        self.assertEqual(t10_c.courier_id, self.courier_1.pk)
        self.assertEqual(t10_c.reason_code, ReasonCode.COURIER_REFUSED)
        self.assertEqual(order.status, OrderStatus.PROCESSING)
        self.assertIsNone(order.courier_id)
        self.assertIsNone(order.courier_assigned_at)
        self.assertEqual(order.ready_at, orig_ready)
        self.assertEqual(order.confirmed_at, orig_confirmed)

        # Second courier picks it up, then admin removes courier (T10 by admin)
        assign_courier_atomic(order.pk, self.courier_2)
        t10_a = admin_remove_courier(order.pk, self.admin, "Кур'єр не виходить на зв'язок")
        order.refresh_from_db()
        self.assertEqual(t10_a.code, Transition.COURIER_RELEASE)
        self.assertEqual(t10_a.courier_id, self.courier_2.pk)
        self.assertEqual(t10_a.reason_code, ReasonCode.ADMIN_REMOVED_COURIER)
        self.assertEqual(order.status, OrderStatus.PROCESSING)
        self.assertIsNone(order.courier_id)
        self.assertEqual(order.ready_at, orig_ready)

    def test_t14_delivery_failed_card_and_cash_and_reason_validation(self) -> None:
        # Cash delivery_failed -> payment_status becomes UNPAID, settlement hook runs
        cash_order = self._new_order(payment_method=PaymentMethod.CASH)
        confirm_order(cash_order.pk, self.partner_1)
        assign_courier_atomic(cash_order.pk, self.courier_1)
        mark_order_ready(cash_order.pk, self.partner_1)
        mark_order_picked_up(cash_order.pk, self.courier_1)

        # 'other' requires non-empty text
        with self.assertRaises(ValidationFailed):
            fail_order_delivery(cash_order.pk, self.courier_1, ReasonCode.OTHER, "   ")
        # invalid reason code rejected
        with self.assertRaises(ValidationFailed):
            fail_order_delivery(
                cash_order.pk, self.courier_1, ReasonCode.PARTNER_CANCELLED, "nope"
            )

        with mock.patch("orders.services._on_order_settled") as settled_mock:
            t14_cash = fail_order_delivery(
                cash_order.pk,
                self.courier_1,
                ReasonCode.CLIENT_REFUSED,
                "Відмовився забирати",
            )
            settled_mock.assert_called_once()

        cash_order.refresh_from_db()
        self.assertEqual(t14_cash.code, Transition.COURIER_DELIVERY_FAILED)
        self.assertEqual(t14_cash.courier_id, self.courier_1.pk)
        self.assertEqual(cash_order.status, OrderStatus.DELIVERY_FAILED)
        self.assertEqual(cash_order.payment_status, PaymentStatus.UNPAID)
        self.assertEqual(cash_order.outcome_reason_code, ReasonCode.CLIENT_REFUSED)

        # Card delivery_failed with OTHER + text -> payment_status remains PAID (no refund)
        card_order = self._new_order(payment_method=PaymentMethod.CARD)
        confirm_order(card_order.pk, self.partner_1)
        assign_courier_atomic(card_order.pk, self.courier_1)
        mark_order_ready(card_order.pk, self.partner_1)
        mark_order_picked_up(card_order.pk, self.courier_1)

        with mock.patch("orders.services._on_order_settled") as settled_mock:
            t14_card = fail_order_delivery(
                card_order.pk,
                self.courier_1,
                ReasonCode.OTHER,
                "Закритий двір без доступу",
            )
            settled_mock.assert_called_once()

        card_order.refresh_from_db()
        self.assertEqual(t14_card.code, Transition.COURIER_DELIVERY_FAILED)
        self.assertEqual(card_order.status, OrderStatus.DELIVERY_FAILED)
        self.assertEqual(card_order.payment_status, PaymentStatus.PAID)
        self.assertEqual(card_order.outcome_reason_code, ReasonCode.OTHER)
        self.assertEqual(card_order.outcome_reason_text, "Закритий двір без доступу")

    def test_t6_guards_offline_busy_cash_limit_and_expired(self) -> None:
        o1 = self._new_order(payment_method=PaymentMethod.CASH)
        o2 = self._new_order(payment_method=PaymentMethod.CARD)
        confirm_order(o1.pk, self.partner_1)
        confirm_order(o2.pk, self.partner_1)

        # Offline courier blocked
        CourierProfile.objects.filter(user=self.courier_1).update(is_online=False)
        with self.assertRaises(ValidationFailed):
            assign_courier_atomic(o1.pk, self.courier_1)
        CourierProfile.objects.filter(user=self.courier_1).update(is_online=True)

        # Cash limit reached blocks cash order, allows card order
        with mock.patch(
            "orders.services._get_courier_cash_on_hand",
            return_value=Decimal("2000.00"),
        ):
            with self.assertRaises(CashLimitReached):
                assign_courier_atomic(o1.pk, self.courier_1)
            t6_card = assign_courier_atomic(o2.pk, self.courier_1)
            self.assertEqual(t6_card.code, Transition.COURIER_ACCEPT)

        # Busy courier cannot accept second order
        with self.assertRaises(CourierBusy):
            assign_courier_atomic(o1.pk, self.courier_1)

        # Overdue processing order cannot be accepted via T6
        now = timezone.now()
        overdue = self._new_order(payment_method=PaymentMethod.CARD)
        confirm_order(overdue.pk, self.partner_1, now=now - timedelta(minutes=31))
        with self.assertRaises(OrderUnavailable):
            assign_courier_atomic(overdue.pk, self.courier_2, now=now)

    def test_t1_overdue_commits_t4_before_raising_order_unavailable(self) -> None:
        """Critical invariant: T4 is committed in separate atomic block before raising."""
        now = timezone.now()
        order = self._new_order(
            payment_method=PaymentMethod.CARD,
            created_at=now - timedelta(minutes=15),
        )

        with self.assertRaises(OrderUnavailable):
            confirm_order(order.pk, self.partner_1, now=now)

        # Verify T4 was committed and NOT rolled back by OrderUnavailable!
        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatus.CANCELLED)
        self.assertEqual(order.outcome_reason_code, ReasonCode.PARTNER_TIMEOUT)
        self.assertEqual(order.closed_by_role, ActorRole.SYSTEM)
        self.assertIsNone(order.closed_by_id)
        self.assertEqual(order.payment_status, PaymentStatus.REFUNDED)

        log = OrderStatusTransition.objects.get(order=order)
        self.assertEqual(log.code, Transition.PARTNER_TIMEOUT)
        self.assertEqual(log.actor_role, ActorRole.SYSTEM)
        self.assertIsNone(log.actor_id)

    def test_negative_matrix_rejects_all_invalid_transitions_without_db_mutation(self) -> None:
        """Exhaustively test all (from_status, to_status, actor_role) pairs outside Table 4.1."""
        allowed_triples = {
            (from_s, to_s, role) for _code, from_s, to_s, role in VALID_TRANSITION_TUPLES
        }

        # Prepare one real locked order for each of the 7 statuses.
        orders_by_status: dict[str, Order] = {}

        o_pending = self._new_order()
        orders_by_status[OrderStatus.PENDING_PARTNER] = o_pending

        o_proc = self._new_order()
        confirm_order(o_proc.pk, self.partner_1)
        orders_by_status[OrderStatus.PROCESSING] = o_proc

        o_assigned = self._new_order()
        confirm_order(o_assigned.pk, self.partner_1)
        assign_courier_atomic(o_assigned.pk, self.courier_1)
        orders_by_status[OrderStatus.COURIER_ASSIGNED] = o_assigned

        o_ind = self._new_order()
        confirm_order(o_ind.pk, self.partner_1)
        assign_courier_atomic(o_ind.pk, self.courier_2)
        mark_order_ready(o_ind.pk, self.partner_1)
        mark_order_picked_up(o_ind.pk, self.courier_2)
        orders_by_status[OrderStatus.IN_DELIVERY] = o_ind

        # Create separate couriers or reuse after finalizing to obtain final orders
        o_cancelled = self._new_order()
        cancel_order_by_client(o_cancelled.pk, self.client_1)
        orders_by_status[OrderStatus.CANCELLED] = o_cancelled

        o_delivered = self._new_order()
        confirm_order(o_delivered.pk, self.partner_1)
        c3 = register_courier(
            email="matrix.courier3@example.com",
            password="CourierPassword123!",
            full_name="Кур'єр 3",
            phone="+380931112255",
            transport_type=CourierTransportType.FOOT,
        )
        c3 = verify_user(c3, actor=self.admin)
        CourierProfile.objects.filter(user=c3).update(is_online=True)
        assign_courier_atomic(o_delivered.pk, c3)
        mark_order_ready(o_delivered.pk, self.partner_1)
        mark_order_picked_up(o_delivered.pk, c3)
        complete_order_delivery(o_delivered.pk, c3)
        orders_by_status[OrderStatus.DELIVERED] = o_delivered

        o_failed = self._new_order()
        confirm_order(o_failed.pk, self.partner_1)
        assign_courier_atomic(o_failed.pk, c3)
        mark_order_ready(o_failed.pk, self.partner_1)
        mark_order_picked_up(o_failed.pk, c3)
        fail_order_delivery(o_failed.pk, c3, ReasonCode.CLIENT_UNREACHABLE)
        orders_by_status[OrderStatus.DELIVERY_FAILED] = o_failed

        actors_by_role = {
            ActorRole.CLIENT: self.client_1,
            ActorRole.PARTNER: self.partner_1,
            ActorRole.COURIER: self.courier_1,
            ActorRole.ADMIN: self.admin,
            ActorRole.SYSTEM: None,
        }

        checked_count = 0
        for from_status, order in orders_by_status.items():
            for to_status in OrderStatus.values:
                for role in ActorRole.values:
                    if (from_status, to_status, role) in allowed_triples:
                        continue
                    checked_count += 1
                    before_logs = OrderStatusTransition.objects.filter(order=order).count()
                    with self.assertRaises(
                        InvalidTransition,
                        msg=f"Expected InvalidTransition for {(from_status, to_status, role)}",
                    ):
                        with transaction.atomic():
                            locked = Order.objects.select_for_update().get(pk=order.pk)
                            apply_transition(
                                locked,
                                to_status=to_status,
                                actor=actors_by_role[role],
                                actor_role=role,
                                reason_text="Причина",
                            )
                    order.refresh_from_db()
                    self.assertEqual(order.status, from_status)
                    self.assertEqual(
                        OrderStatusTransition.objects.filter(order=order).count(),
                        before_logs,
                    )

        # 7 * 7 * 5 = 245 total triples minus 17 valid = 228 invalid triples verified!
        self.assertEqual(checked_count, 7 * 7 * 5 - len(VALID_TRANSITION_TUPLES))

    def test_ready_at_idempotency_permissions_and_db_trigger_immutability(self) -> None:
        order = self._new_order()
        # Not allowed in pending_partner
        with self.assertRaises(InvalidTransition):
            mark_order_ready(order.pk, self.partner_1)

        confirm_order(order.pk, self.partner_1)

        # Foreign partner gets 403
        with self.assertRaises(DomainError) as ctx:
            mark_order_ready(order.pk, self.partner_2)
        self.assertEqual(ctx.exception.http_status, 403)

        # First mark in processing sets ready_at without changing status or adding transition
        marked = mark_order_ready(order.pk, self.partner_1)
        first_ready_at = marked.ready_at
        self.assertIsNotNone(first_ready_at)
        self.assertEqual(marked.status, OrderStatus.PROCESSING)
        self.assertEqual(OrderStatusTransition.objects.filter(order=order).count(), 1)

        # Second mark is idempotent and keeps original ready_at
        marked_again = mark_order_ready(order.pk, self.partner_1)
        self.assertEqual(marked_again.ready_at, first_ready_at)

        # DB trigger forbids clearing or overwriting ready_at
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Order.objects.filter(pk=order.pk).update(ready_at=None)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Order.objects.filter(pk=order.pk).update(
                    ready_at=first_ready_at + timedelta(minutes=1)
                )

        # Not allowed once in_delivery
        assign_courier_atomic(order.pk, self.courier_1)
        mark_order_picked_up(order.pk, self.courier_1)
        with self.assertRaises(InvalidTransition):
            mark_order_ready(order.pk, self.partner_1)

    def test_ownership_isolation_and_transition_log_append_only_trigger(self) -> None:
        order = self._new_order()

        # Another client cannot cancel
        with self.assertRaises(DomainError) as ctx_c:
            cancel_order_by_client(order.pk, self.client_2)
        self.assertEqual(ctx_c.exception.http_status, 403)

        # Another partner cannot confirm/reject/cancel
        with self.assertRaises(DomainError) as ctx_p:
            confirm_order(order.pk, self.partner_2)
        self.assertEqual(ctx_p.exception.http_status, 403)

        log = confirm_order(order.pk, self.partner_1)
        assign_courier_atomic(order.pk, self.courier_1)
        mark_order_ready(order.pk, self.partner_1)

        # Another courier cannot pickup or refuse
        with self.assertRaises(DomainError) as ctx_k1:
            mark_order_picked_up(order.pk, self.courier_2)
        self.assertEqual(ctx_k1.exception.http_status, 403)
        with self.assertRaises(DomainError) as ctx_k2:
            release_courier(order.pk, self.courier_2, "Чуже")
        self.assertEqual(ctx_k2.exception.http_status, 403)

        # OrderStatusTransition is strictly append-only (UPDATE & DELETE blocked by PG trigger)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                OrderStatusTransition.objects.filter(pk=log.pk).update(
                    reason_text="Підробка"
                )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                OrderStatusTransition.objects.filter(pk=log.pk).delete()


class TimeoutsCommandAndConcurrencyTests(TransactionTestCase):
    """Test `process_order_timeouts`, T10 timeout preservation, skip_locked, and concurrency."""

    def setUp(self) -> None:
        actors = _create_base_actors("timeout")
        self.admin: User = actors["admin"]
        self.client_1: User = actors["client_1"]
        self.partner_1: User = actors["partner_1"]
        self.venue_1: Venue = actors["venue_1"]
        self.courier_1: User = actors["courier_1"]

    def test_process_order_timeouts_command_handles_t4_t8_and_skips_fresh_and_assigned(
        self,
    ) -> None:
        now = timezone.now()
        overdue_pending = _make_order_direct(
            client=self.client_1,
            venue=self.venue_1,
            payment_method=PaymentMethod.CARD,
            created_at=now - timedelta(minutes=12),
        )
        fresh_pending = _make_order_direct(
            client=self.client_1,
            venue=self.venue_1,
            payment_method=PaymentMethod.CARD,
            created_at=now - timedelta(minutes=2),
        )
        overdue_processing = _make_order_direct(
            client=self.client_1,
            venue=self.venue_1,
            payment_method=PaymentMethod.CARD,
            created_at=now - timedelta(minutes=40),
        )
        confirm_order(
            overdue_processing.pk,
            self.partner_1,
            now=now - timedelta(minutes=35),
        )
        fresh_processing = _make_order_direct(
            client=self.client_1,
            venue=self.venue_1,
            payment_method=PaymentMethod.CASH,
            created_at=now - timedelta(minutes=10),
        )
        confirm_order(
            fresh_processing.pk,
            self.partner_1,
            now=now - timedelta(minutes=5),
        )
        # Assigned courier order must NOT be cancelled even if confirmed_at is old
        old_assigned = _make_order_direct(
            client=self.client_1,
            venue=self.venue_1,
            payment_method=PaymentMethod.CARD,
            created_at=now - timedelta(minutes=45),
        )
        confirm_order(old_assigned.pk, self.partner_1, now=now - timedelta(minutes=40))
        assign_courier_atomic(
            old_assigned.pk,
            self.courier_1,
            now=now - timedelta(minutes=35),
        )

        # Released order after T10 keeps original confirmed_at -> still expires on T8!
        released_overdue = _make_order_direct(
            client=self.client_1,
            venue=self.venue_1,
            payment_method=PaymentMethod.CARD,
            created_at=now - timedelta(minutes=40),
        )
        confirm_order(
            released_overdue.pk,
            self.partner_1,
            now=now - timedelta(minutes=35),
        )
        c2 = register_courier(
            email="timeout.c2@example.com",
            password="CourierPassword123!",
            full_name="Кур'єр Т",
            phone="+380931112299",
            transport_type=CourierTransportType.FOOT,
        )
        c2 = verify_user(c2, actor=self.admin)
        CourierProfile.objects.filter(user=c2).update(is_online=True)
        assign_courier_atomic(
            released_overdue.pk,
            c2,
            now=now - timedelta(minutes=25),
        )
        release_courier(
            released_overdue.pk,
            c2,
            "Не встигаю",
            now=now - timedelta(minutes=20),
        )

        out = io.StringIO()
        call_command("process_order_timeouts", stdout=out)
        output = out.getvalue()
        self.assertIn("partner_timeout=1", output)
        self.assertIn("courier_timeout=2", output)

        overdue_pending.refresh_from_db()
        fresh_pending.refresh_from_db()
        overdue_processing.refresh_from_db()
        fresh_processing.refresh_from_db()
        old_assigned.refresh_from_db()
        released_overdue.refresh_from_db()

        self.assertEqual(overdue_pending.status, OrderStatus.CANCELLED)
        self.assertEqual(overdue_pending.outcome_reason_code, ReasonCode.PARTNER_TIMEOUT)
        self.assertEqual(fresh_pending.status, OrderStatus.PENDING_PARTNER)
        self.assertEqual(overdue_processing.status, OrderStatus.CANCELLED)
        self.assertEqual(overdue_processing.outcome_reason_code, ReasonCode.COURIER_TIMEOUT)
        self.assertEqual(fresh_processing.status, OrderStatus.PROCESSING)
        self.assertEqual(old_assigned.status, OrderStatus.COURIER_ASSIGNED)
        self.assertEqual(released_overdue.status, OrderStatus.CANCELLED)
        self.assertEqual(released_overdue.outcome_reason_code, ReasonCode.COURIER_TIMEOUT)

    def test_skip_locked_skips_locked_order_and_concurrent_runs_have_no_duplicates(
        self,
    ) -> None:
        now = timezone.now()
        locked_order = _make_order_direct(
            client=self.client_1,
            venue=self.venue_1,
            created_at=now - timedelta(minutes=15),
        )
        unlocked_order = _make_order_direct(
            client=self.client_1,
            venue=self.venue_1,
            created_at=now - timedelta(minutes=15),
        )

        lock_acquired = threading.Event()
        release_lock = threading.Event()
        thread_errors: list[BaseException] = []

        def hold_lock() -> None:
            close_old_connections()
            try:
                with transaction.atomic():
                    Order.objects.select_for_update().get(pk=locked_order.pk)
                    lock_acquired.set()
                    release_lock.wait(timeout=5)
            except BaseException as exc:
                thread_errors.append(exc)
            finally:
                close_old_connections()

        holder = threading.Thread(target=hold_lock)
        holder.start()
        try:
            self.assertTrue(lock_acquired.wait(timeout=5))
            counts = process_all_overdue_orders(now=now)
            self.assertEqual(counts["partner_timeout"], 1)
            unlocked_order.refresh_from_db()
            locked_order.refresh_from_db()
            self.assertEqual(unlocked_order.status, OrderStatus.CANCELLED)
            self.assertEqual(locked_order.status, OrderStatus.PENDING_PARTNER)
        finally:
            release_lock.set()
            holder.join(timeout=5)

        self.assertEqual(thread_errors, [])

        # Now run two concurrent process_order_timeouts instances via Barrier over 4 overdue orders
        batch = [
            locked_order,
            *[
                _make_order_direct(
                    client=self.client_1,
                    venue=self.venue_1,
                    created_at=now - timedelta(minutes=15),
                )
                for _ in range(3)
            ],
        ]
        barrier = threading.Barrier(2)
        results: list[dict[str, int]] = []
        run_errors: list[BaseException] = []

        def worker() -> None:
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                results.append(process_all_overdue_orders(now=now))
            except BaseException as exc:
                run_errors.append(exc)
            finally:
                close_old_connections()

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        self.assertEqual(run_errors, [])
        self.assertEqual(sum(r["partner_timeout"] for r in results), len(batch))
        for order in batch:
            order.refresh_from_db()
            self.assertEqual(order.status, OrderStatus.CANCELLED)
            self.assertEqual(
                OrderStatusTransition.objects.filter(
                    order=order, code=Transition.PARTNER_TIMEOUT
                ).count(),
                1,
            )


class PartnerDashboardAndPollingHttpTests(TestCase):
    """HTTP, CSRF, RBAC, lazy-timeout, and JSON polling tests for client & partner flows."""

    @classmethod
    def setUpTestData(cls) -> None:
        actors = _create_base_actors("http")
        cls.admin: User = actors["admin"]
        cls.client_1: User = actors["client_1"]
        cls.client_2: User = actors["client_2"]
        cls.partner_1: User = actors["partner_1"]
        cls.partner_2: User = actors["partner_2"]
        cls.venue_1: Venue = actors["venue_1"]
        cls.courier_1: User = actors["courier_1"]

    def test_polling_endpoints_rbac_and_ownership(self) -> None:
        order = _make_order_direct(client=self.client_1, venue=self.venue_1)
        status_url = reverse("orders:status_poll", args=[order.pk])
        partner_poll_url = reverse("orders:partner_orders_poll")
        partner_dash_url = reverse("orders:partner_dashboard")

        # Anonymous: HTML redirects to login, AJAX returns 401 JSON
        self.assertEqual(self.client.get(partner_dash_url).status_code, 302)
        anon_poll = self.client.get(status_url, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(anon_poll.status_code, 401)
        self.assertEqual(anon_poll.json()["error"]["code"], "authentication_required")

        # Wrong role gets 403
        self.client.force_login(self.client_1)
        self.assertEqual(self.client.get(partner_dash_url).status_code, 403)
        wrong_poll = self.client.get(
            partner_poll_url, HTTP_X_REQUESTED_WITH="XMLHttpRequest"
        )
        self.assertEqual(wrong_poll.status_code, 403)

        # Client 2 cannot poll Client 1's order -> 403 JSON
        self.client.force_login(self.client_2)
        foreign_poll = self.client.get(
            status_url, HTTP_X_REQUESTED_WITH="XMLHttpRequest"
        )
        self.assertEqual(foreign_poll.status_code, 403)
        self.assertEqual(foreign_poll.json()["error"]["code"], "forbidden")

        # Non-existent order -> 404 JSON
        missing_poll = self.client.get(
            reverse("orders:status_poll", args=[999999]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(missing_poll.status_code, 404)
        self.assertEqual(missing_poll.json()["error"]["code"], "not_found")

        # Unverified partner blocked from dashboard and polling
        unverified_p = register_partner(
            email="http.unverified.p@example.com",
            password="PartnerPassword123!",
            full_name="Неверифікований",
        )
        self.client.force_login(unverified_p)
        self.assertRedirects(
            self.client.get(partner_dash_url),
            reverse("accounts:pending_verification"),
        )
        unv_poll = self.client.get(
            partner_poll_url, HTTP_X_REQUESTED_WITH="XMLHttpRequest"
        )
        self.assertEqual(unv_poll.status_code, 403)
        self.assertEqual(unv_poll.json()["error"]["code"], "verification_required")

    def test_client_order_detail_cancel_and_status_polling_flow(self) -> None:
        order = _make_order_direct(
            client=self.client_1,
            venue=self.venue_1,
            payment_method=PaymentMethod.CARD,
        )
        http = Client(enforce_csrf_checks=True)
        http.force_login(self.client_1)

        detail_url = reverse("orders:detail", args=[order.pk])
        poll_url = reverse("orders:status_poll", args=[order.pk])
        cancel_url = reverse("orders:cancel_by_client", args=[order.pk])

        # Initial GET shows stepper, cancel form, and no duplicate HTML IDs
        resp = http.get(detail_url)
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        id_counts = Counter(re.findall(r'\bid="([^"]+)"', html))
        self.assertEqual({k: v for k, v in id_counts.items() if v > 1}, {})
        self.assertContains(resp, "sdClientCancelForm")
        self.assertContains(resp, "Очікує підтвердження")

        # Poll returns structured payload with can_cancel=True
        poll1 = http.get(poll_url, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(poll1.status_code, 200)
        data1 = poll1.json()["data"]
        self.assertEqual(data1["status"], OrderStatus.PENDING_PARTNER)
        self.assertTrue(data1["can_cancel"])
        self.assertFalse(data1["is_final"])

        # Partner confirms -> poll reflects processing & "Готується", client cancel rejected (409)
        confirm_order(order.pk, self.partner_1)
        poll2 = http.get(poll_url, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        data2 = poll2.json()["data"]
        self.assertEqual(data2["status"], OrderStatus.PROCESSING)
        self.assertFalse(data2["can_cancel"])
        self.assertEqual(data2["ready_label"], "Готується")

        csrf = http.cookies["csrftoken"].value
        late_cancel = http.post(
            cancel_url,
            data=json.dumps({"reason_text": "Хочу скасувати"}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf,
        )
        self.assertEqual(late_cancel.status_code, 409)
        self.assertEqual(late_cancel.json()["error"]["code"], "invalid_transition")

        # Partner marks ready -> poll shows "Готове до видачі" while status stays processing
        mark_order_ready(order.pk, self.partner_1)
        poll3 = http.get(poll_url, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        data3 = poll3.json()["data"]
        self.assertEqual(data3["status"], OrderStatus.PROCESSING)
        self.assertTrue(data3["is_ready"])
        self.assertEqual(data3["ready_label"], "Готове до видачі")

        # Client cancels a fresh pending order via AJAX POST with CSRF
        order2 = _make_order_direct(
            client=self.client_1,
            venue=self.venue_1,
            payment_method=PaymentMethod.CARD,
        )
        cancel_resp = http.post(
            reverse("orders:cancel_by_client", args=[order2.pk]),
            data=json.dumps({"reason_text": "Змінились плани"}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf,
        )
        self.assertEqual(cancel_resp.status_code, 200)
        cdata = cancel_resp.json()["data"]
        self.assertEqual(cdata["status"], OrderStatus.CANCELLED)
        self.assertTrue(cdata["is_final"])
        self.assertEqual(cdata["payment_status"], PaymentStatus.REFUNDED)

    def test_partner_dashboard_actions_polling_and_lazy_expiration(self) -> None:
        now = timezone.now()
        o_confirm = _make_order_direct(client=self.client_1, venue=self.venue_1)
        o_reject = _make_order_direct(client=self.client_1, venue=self.venue_1)
        o_overdue = _make_order_direct(
            client=self.client_1,
            venue=self.venue_1,
            created_at=now - timedelta(minutes=15),
        )

        p_http = Client(enforce_csrf_checks=True)
        p_http.force_login(self.partner_1)

        # GET dashboard triggers lazy expiration for o_overdue and renders incoming orders
        dash_resp = p_http.get(reverse("orders:partner_dashboard"))
        self.assertEqual(dash_resp.status_code, 200)
        html = dash_resp.content.decode()
        id_counts = Counter(re.findall(r'\bid="([^"]+)"', html))
        self.assertEqual({k: v for k, v in id_counts.items() if v > 1}, {})
        o_overdue.refresh_from_db()
        self.assertEqual(o_overdue.status, OrderStatus.CANCELLED)
        self.assertEqual(o_overdue.outcome_reason_code, ReasonCode.PARTNER_TIMEOUT)
        csrf = p_http.cookies["csrftoken"].value

        # Poll returns 2 incoming, 0 active, 1 history
        poll_resp = p_http.get(
            reverse("orders:partner_orders_poll"),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(poll_resp.status_code, 200)
        pdata = poll_resp.json()["data"]
        self.assertEqual(pdata["counts"], {"incoming": 2, "active": 0, "history": 1})

        # Confirm o_confirm via AJAX POST
        r_confirm = p_http.post(
            reverse("orders:partner_order_confirm", args=[o_confirm.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf,
        )
        self.assertEqual(r_confirm.status_code, 200)
        self.assertEqual(r_confirm.json()["data"]["status"], OrderStatus.PROCESSING)

        # Mark o_confirm ready via AJAX POST
        r_ready = p_http.post(
            reverse("orders:partner_order_ready", args=[o_confirm.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf,
        )
        self.assertEqual(r_ready.status_code, 200)
        self.assertTrue(r_ready.json()["data"]["is_ready"])

        # Reject o_reject without reason -> 400 validation_failed
        r_reject_bad = p_http.post(
            reverse("orders:partner_order_reject", args=[o_reject.pk]),
            data=json.dumps({"reason_text": "   "}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf,
        )
        self.assertEqual(r_reject_bad.status_code, 400)
        self.assertEqual(r_reject_bad.json()["error"]["code"], "validation_failed")

        # Reject o_reject with reason -> 200
        r_reject_ok = p_http.post(
            reverse("orders:partner_order_reject", args=[o_reject.pk]),
            data=json.dumps({"reason_text": "Немає продуктів"}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf,
        )
        self.assertEqual(r_reject_ok.status_code, 200)
        self.assertEqual(r_reject_ok.json()["data"]["status"], OrderStatus.CANCELLED)

        # Cancel o_confirm before pickup with reason (T7)
        r_cancel = p_http.post(
            reverse("orders:partner_order_cancel", args=[o_confirm.pk]),
            data=json.dumps({"reason_text": "Аварія на кухні"}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf,
        )
        self.assertEqual(r_cancel.status_code, 200)
        o_confirm.refresh_from_db()
        self.assertEqual(o_confirm.status, OrderStatus.CANCELLED)

        # Foreign partner trying to confirm partner_1's order gets 403 JSON
        o_foreign = _make_order_direct(client=self.client_1, venue=self.venue_1)
        p2_http = Client()
        p2_http.force_login(self.partner_2)
        r_forbid = p2_http.post(
            reverse("orders:partner_order_confirm", args=[o_foreign.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(r_forbid.status_code, 403)

    def test_client_status_poll_triggers_lazy_timeout_expiration(self) -> None:
        now = timezone.now()
        overdue = _make_order_direct(
            client=self.client_1,
            venue=self.venue_1,
            payment_method=PaymentMethod.CARD,
            created_at=now - timedelta(minutes=12),
        )
        self.client.force_login(self.client_1)
        resp = self.client.get(
            reverse("orders:status_poll", args=[overdue.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()["data"]
        self.assertEqual(data["status"], OrderStatus.CANCELLED)
        self.assertEqual(data["outcome_reason_code"], ReasonCode.PARTNER_TIMEOUT)
        self.assertEqual(data["payment_status"], PaymentStatus.REFUNDED)
        self.assertTrue(data["is_final"])

    def test_lazy_courier_timeout_t8_via_client_and_partner_polling(self) -> None:
        now = timezone.now()
        # 1. Overdue processing order expired lazily via client status polling
        o_client_poll = _make_order_direct(
            client=self.client_1,
            venue=self.venue_1,
            payment_method=PaymentMethod.CARD,
            created_at=now - timedelta(minutes=40),
        )
        confirm_order(o_client_poll.pk, self.partner_1, now=now - timedelta(minutes=35))

        self.client.force_login(self.client_1)
        resp_c = self.client.get(reverse("orders:status_poll", args=[o_client_poll.pk]))
        self.assertEqual(resp_c.status_code, 200)
        cdata = resp_c.json()["data"]
        self.assertEqual(cdata["status"], OrderStatus.CANCELLED)
        self.assertEqual(cdata["outcome_reason_code"], ReasonCode.COURIER_TIMEOUT)
        self.assertEqual(cdata["payment_status"], PaymentStatus.REFUNDED)

        # 2. Overdue processing order expired lazily via partner polling endpoint
        o_partner_poll = _make_order_direct(
            client=self.client_1,
            venue=self.venue_1,
            payment_method=PaymentMethod.CASH,
            created_at=now - timedelta(minutes=40),
        )
        confirm_order(o_partner_poll.pk, self.partner_1, now=now - timedelta(minutes=35))

        self.client.force_login(self.partner_1)
        resp_p = self.client.get(reverse("orders:partner_orders_poll"))
        self.assertEqual(resp_p.status_code, 200)
        o_partner_poll.refresh_from_db()
        self.assertEqual(o_partner_poll.status, OrderStatus.CANCELLED)
        self.assertEqual(o_partner_poll.outcome_reason_code, ReasonCode.COURIER_TIMEOUT)
        self.assertEqual(o_partner_poll.payment_status, PaymentStatus.PENDING)

    def test_polling_json_401_without_ajax_header_and_full_cross_user_idor_isolation(
        self,
    ) -> None:
        now = timezone.now()
        pending_order = _make_order_direct(
            client=self.client_1,
            venue=self.venue_1,
            created_at=now - timedelta(minutes=15),  # overdue to verify no pre-auth mutation
        )
        processing_order = _make_order_direct(client=self.client_1, venue=self.venue_1)
        confirm_order(processing_order.pk, self.partner_1)

        status_url = reverse("orders:status_poll", args=[pending_order.pk])
        partner_poll_url = reverse("orders:partner_orders_poll")

        # 1. Anonymous plain GET (no XMLHttpRequest header) to polling endpoints -> 401 JSON (never 302)
        anon_client = Client()
        r_anon_status = anon_client.get(status_url)
        self.assertEqual(r_anon_status.status_code, 401)
        self.assertEqual(r_anon_status.json()["error"]["code"], "authentication_required")

        r_anon_partner = anon_client.get(partner_poll_url)
        self.assertEqual(r_anon_partner.status_code, 401)
        self.assertEqual(r_anon_partner.json()["error"]["code"], "authentication_required")

        # 2. Wrong role & unverified partner plain GET to polling endpoints -> 403 JSON
        c1_http = Client()
        c1_http.force_login(self.client_1)
        r_wrong_partner_poll = c1_http.get(partner_poll_url)
        self.assertEqual(r_wrong_partner_poll.status_code, 403)
        self.assertEqual(r_wrong_partner_poll.json()["error"]["code"], "forbidden")

        unv_partner = register_partner(
            email="idor.unverified@example.com",
            password="PartnerPassword123!",
            full_name="Неверифікований IDOR",
        )
        unv_http = Client()
        unv_http.force_login(unv_partner)
        r_unv_poll = unv_http.get(partner_poll_url)
        self.assertEqual(r_unv_poll.status_code, 403)
        self.assertEqual(r_unv_poll.json()["error"]["code"], "verification_required")

        # 3. Client 2 cannot poll or cancel Client 1's order (403), and overdue order is NOT mutated
        c2_http = Client()
        c2_http.force_login(self.client_2)
        r_c2_poll = c2_http.get(status_url)
        self.assertEqual(r_c2_poll.status_code, 403)
        self.assertEqual(r_c2_poll.json()["error"]["code"], "forbidden")
        pending_order.refresh_from_db()
        self.assertEqual(pending_order.status, OrderStatus.PENDING_PARTNER)

        r_c2_cancel_html = c2_http.post(
            reverse("orders:cancel_by_client", args=[pending_order.pk]),
            data={"reason_text": "Чуже"},
        )
        self.assertEqual(r_c2_cancel_html.status_code, 403)
        r_c2_cancel_ajax = c2_http.post(
            reverse("orders:cancel_by_client", args=[pending_order.pk]),
            data=json.dumps({"reason_text": "Чуже"}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(r_c2_cancel_ajax.status_code, 403)

        # 4. Partner 2 cannot see Partner 1's orders or invoke any partner action (403 HTML & AJAX)
        p2_http = Client()
        p2_http.force_login(self.partner_2)
        p2_poll = p2_http.get(partner_poll_url)
        self.assertEqual(p2_poll.status_code, 200)
        self.assertEqual(
            p2_poll.json()["data"]["counts"],
            {"incoming": 0, "active": 0, "history": 0},
        )
        p2_dash = p2_http.get(reverse("orders:partner_dashboard"))
        self.assertEqual(p2_dash.status_code, 200)
        self.assertNotContains(p2_dash, f"Замовлення №{pending_order.pk}")
        self.assertNotContains(p2_dash, f"Замовлення №{processing_order.pk}")

        foreign_actions = [
            (reverse("orders:partner_order_confirm", args=[pending_order.pk]), {}),
            (
                reverse("orders:partner_order_reject", args=[pending_order.pk]),
                {"reason_text": "Чуже"},
            ),
            (reverse("orders:partner_order_ready", args=[processing_order.pk]), {}),
            (
                reverse("orders:partner_order_cancel", args=[processing_order.pk]),
                {"reason_text": "Чуже"},
            ),
        ]
        for url, payload in foreign_actions:
            with self.subTest(url=url):
                r_html = p2_http.post(url, data=payload)
                self.assertEqual(r_html.status_code, 403)
                r_ajax = p2_http.post(
                    url,
                    data=json.dumps(payload),
                    content_type="application/json",
                    HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                )
                self.assertEqual(r_ajax.status_code, 403)


class ArchitecturalOrderStatusASTTests(TestCase):
    """Static AST check: Order.status may ONLY be mutated inside orders/services.py."""

    @staticmethod
    def _find_status_mutation_violations(source: str, display_path: str) -> list[str]:
        tree = ast.parse(source, filename=display_path)
        violations: list[str] = []

        for node in ast.walk(tree):
            # 1. Direct attribute assignment `obj.status = ...` on any non-ClientDebt object
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if (
                        isinstance(target, ast.Attribute)
                        and target.attr == "status"
                        and not (
                            isinstance(target.value, ast.Name)
                            and "debt" in target.value.id.lower()
                        )
                    ):
                        violations.append(
                            f"{display_path}:{node.lineno} direct `.status =` assignment"
                        )
            elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
                target = node.target
                if (
                    isinstance(target, ast.Attribute)
                    and target.attr == "status"
                    and not (
                        isinstance(target.value, ast.Name)
                        and "debt" in target.value.id.lower()
                    )
                ):
                    violations.append(
                        f"{display_path}:{node.lineno} direct `.status` mutation"
                    )
            elif isinstance(node, ast.Call):
                # 2. `.update(status=...)` or `.update(**{"status": ...})`
                if isinstance(node.func, ast.Attribute) and node.func.attr == "update":
                    has_status_kw = any(kw.arg == "status" for kw in node.keywords)
                    has_status_dict_unpack = any(
                        kw.arg is None
                        and isinstance(kw.value, ast.Dict)
                        and any(
                            isinstance(k, ast.Constant) and k.value == "status"
                            for k in kw.value.keys
                        )
                        for kw in node.keywords
                    )
                    if has_status_kw or has_status_dict_unpack:
                        segment = ast.get_source_segment(source, node) or ""
                        if "ClientDebt" not in segment:
                            violations.append(
                                f"{display_path}:{node.lineno} `.update(status=...)` call"
                            )
                # 3. `setattr(obj, "status", ...)`
                elif (
                    isinstance(node.func, ast.Name)
                    and node.func.id == "setattr"
                    and len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant)
                    and node.args[1].value == "status"
                ):
                    violations.append(
                        f"{display_path}:{node.lineno} `setattr(..., 'status', ...)` call"
                    )

        return violations

    def test_ast_detector_catches_forbidden_order_status_mutations(self) -> None:
        self.assertTrue(
            self._find_status_mutation_violations(
                'order.status = "cancelled"\n', "synthetic.py"
            )
        )
        self.assertTrue(
            self._find_status_mutation_violations(
                'Order.objects.filter(pk=1).update(status="cancelled")\n',
                "synthetic.py",
            )
        )
        self.assertTrue(
            self._find_status_mutation_violations(
                'Order.objects.filter(pk=1).update(**{"status": "cancelled"})\n',
                "synthetic.py",
            )
        )
        self.assertTrue(
            self._find_status_mutation_violations(
                'setattr(order, "status", "cancelled")\n', "synthetic.py"
            )
        )

    def test_no_direct_order_status_mutations_outside_orders_services(self) -> None:
        base_dir = Path(settings.BASE_DIR).resolve()
        allowed_service_file = (base_dir / "orders" / "services.py").resolve()
        app_dirs = ("accounts", "catalog", "core", "orders", "courier", "finance", "smartdelivery")

        violations: list[str] = []
        scanned_files = 0

        for app_name in app_dirs:
            app_path = base_dir / app_name
            if not app_path.exists():
                continue
            for py_file in app_path.rglob("*.py"):
                resolved = py_file.resolve()
                rel_parts = resolved.relative_to(base_dir).parts
                if (
                    resolved == allowed_service_file
                    or "migrations" in rel_parts
                    or "tests" in rel_parts
                    or "__pycache__" in rel_parts
                ):
                    continue

                scanned_files += 1
                source = resolved.read_text(encoding="utf-8")
                violations.extend(
                    self._find_status_mutation_violations(
                        source, str(resolved.relative_to(base_dir))
                    )
                )

        self.assertGreaterEqual(
            scanned_files,
            15,
            msg="AST guard must scan actual project source modules.",
        )
        self.assertEqual(
            violations,
            [],
            msg="Found forbidden Order.status mutations outside orders/services.py:\n"
            + "\n".join(violations),
        )
