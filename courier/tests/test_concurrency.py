"""Real PostgreSQL concurrency tests for Stage 5 (`TransactionTestCase` + `threading.Barrier`).

Every worker thread explicitly closes all Django DB connections in a `finally` block
(`django.db.connections.close_all()`) so PostgreSQL never holds lingering sessions
during test database teardown.

Covers all 5 concurrency scenarios required by Stage 5 & 03_FSM_AND_FINANCE.md §8:
1. Two couriers simultaneously accepting the same order (TZ §4.2 mandatory test).
2. One courier simultaneously accepting two different orders + direct DB verification
   of partial unique index `orders_order_one_active_per_courier` raising `IntegrityError`.
3. Race T6 (courier accept) vs T7 (partner cancel) AND T6 vs T8 (courier search timeout).
4. Race T11 (courier pickup) vs T12 (partner cancel before pickup).
5. Race going Offline (`set_courier_online_status(False)`) vs accepting an order (`accept_order`).
"""

from __future__ import annotations

import threading
import uuid
from datetime import timedelta
from decimal import Decimal

from django.db import IntegrityError, connections, transaction
from django.test import TransactionTestCase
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
    CourierBusy,
    InvalidTransition,
    OrderUnavailable,
    ValidationFailed,
)
from core.models import PlatformSettings
from courier.services import (
    accept_order,
    pickup_order,
    set_courier_online_status,
)
from orders.constants import (
    ACTIVE_COURIER_STATUSES,
    OrderStatus,
    PaymentMethod,
    PaymentStatus,
    Transition,
)
from orders.models import Order, OrderItem, OrderStatusTransition
from orders.services import (
    cancel_order_by_partner,
    confirm_order,
    expire_order_if_overdue,
    mark_order_ready,
)


class CourierConcurrencyTests(TransactionTestCase):
    """Multi-threaded concurrency tests executed directly against PostgreSQL."""

    def setUp(self) -> None:
        self.admin = User.objects.create_superuser(
            email="conc.admin@example.com",
            password="AdminPassword123!",
            full_name="Адмін Конкурентність",
        )
        self.client_user = register_client(
            email="conc.client@example.com",
            password="ClientPassword123!",
            full_name="Клієнт Конкурентність",
            phone="+380501112233",
        )
        self.partner = register_partner(
            email="conc.partner@example.com",
            password="PartnerPassword123!",
            full_name="Партнер Конкурентність",
            phone="+380671112233",
        )
        self.partner = verify_user(self.partner, actor=self.admin)

        self.category = VenueCategory.objects.create(
            name="Конкурентні заклади",
            slug="conc-venues",
        )
        self.venue = create_venue_for_partner(
            self.partner,
            {
                "category": self.category,
                "name": "Піца Тест",
                "phone": "+380671112233",
                "address_text": "м. Київ, вул. Хрещатик, 10",
                "latitude": Decimal("50.450100"),
                "longitude": Decimal("30.523400"),
            },
        )

        self.courier_1 = register_courier(
            email="conc.courier1@example.com",
            password="CourierPassword123!",
            full_name="Кур'єр 1",
            phone="+380931112233",
            transport_type=CourierTransportType.BICYCLE,
        )
        self.courier_1 = verify_user(self.courier_1, actor=self.admin)
        set_courier_online_status(self.courier_1, True)

        self.courier_2 = register_courier(
            email="conc.courier2@example.com",
            password="CourierPassword123!",
            full_name="Кур'єр 2",
            phone="+380931112244",
            transport_type=CourierTransportType.SCOOTER,
        )
        self.courier_2 = verify_user(self.courier_2, actor=self.admin)
        set_courier_online_status(self.courier_2, True)

    def _make_processing_order(self, *, confirmed_at=None) -> Order:
        settings_obj = PlatformSettings.load()
        distance_km = Decimal("3.00")
        delivery_fee = (
            settings_obj.delivery_base_fee
            + settings_obj.delivery_fee_per_km * distance_km
        ).quantize(Decimal("0.01"))
        created_at = (
            (confirmed_at - timedelta(minutes=1))
            if confirmed_at
            else timezone.now() - timedelta(minutes=1)
        )
        order = Order.objects.create(
            checkout_token=uuid.uuid4(),
            client=self.client_user,
            venue=self.venue,
            status=OrderStatus.PENDING_PARTNER,
            payment_method=PaymentMethod.CARD,
            payment_status=PaymentStatus.PAID,
            delivery_address_text="м. Київ, вул. Саксаганського, 5",
            delivery_lat=Decimal("50.436000"),
            delivery_lng=Decimal("30.510000"),
            contact_phone="+380501112233",
            distance_km=distance_km,
            items_total=Decimal("250.00"),
            delivery_base_fee=settings_obj.delivery_base_fee,
            delivery_fee_per_km=settings_obj.delivery_fee_per_km,
            delivery_fee=delivery_fee,
            commission_percent=settings_obj.commission_percent,
            created_at=created_at,
        )
        OrderItem.objects.create(
            order=order,
            item_name="Бургер",
            base_price=Decimal("250.00"),
            modifiers_price=Decimal("0.00"),
            quantity=1,
        )
        confirm_order(order.pk, self.partner, now=confirmed_at)
        order.refresh_from_db()
        return order

    def test_1_two_couriers_accept_same_order_simultaneously(self) -> None:
        """TZ §4.2 mandatory test: exactly 1 courier wins, the other gets OrderUnavailable."""
        order = self._make_processing_order()
        barrier = threading.Barrier(2)
        results: list[tuple[int, str]] = []
        results_lock = threading.Lock()

        def worker(courier_user: User) -> None:
            try:
                barrier.wait(timeout=5)
                accept_order(order.pk, courier_user)
                with results_lock:
                    results.append((courier_user.pk, "ok"))
            except OrderUnavailable:
                with results_lock:
                    results.append((courier_user.pk, "unavailable"))
            except BaseException as exc:  # pragma: no cover - fail fast if unexpected
                with results_lock:
                    results.append((courier_user.pk, f"unexpected:{type(exc).__name__}:{exc}"))
            finally:
                connections.close_all()

        t1 = threading.Thread(target=worker, args=(self.courier_1,))
        t2 = threading.Thread(target=worker, args=(self.courier_2,))
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        outcomes = sorted(outcome for _uid, outcome in results)
        self.assertEqual(outcomes, ["ok", "unavailable"])

        winner_id = next(uid for uid, outcome in results if outcome == "ok")
        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatus.COURIER_ASSIGNED)
        self.assertEqual(order.courier_id, winner_id)

        t6_logs = OrderStatusTransition.objects.filter(
            order=order,
            code=Transition.COURIER_ACCEPT,
        )
        self.assertEqual(t6_logs.count(), 1)
        self.assertEqual(t6_logs.first().courier_id, winner_id)

    def test_2_one_courier_accepts_two_orders_and_partial_unique_index_enforces_limit(
        self,
    ) -> None:
        """One courier racing on two orders wins at most 1; partial index blocks DB violation."""
        order_a = self._make_processing_order()
        order_b = self._make_processing_order()
        barrier = threading.Barrier(2)
        outcomes: list[str] = []
        outcomes_lock = threading.Lock()

        def worker(order_id: int) -> None:
            try:
                barrier.wait(timeout=5)
                accept_order(order_id, self.courier_1)
                with outcomes_lock:
                    outcomes.append("ok")
            except CourierBusy:
                with outcomes_lock:
                    outcomes.append("busy")
            except BaseException as exc:  # pragma: no cover
                with outcomes_lock:
                    outcomes.append(f"unexpected:{type(exc).__name__}:{exc}")
            finally:
                connections.close_all()

        t1 = threading.Thread(target=worker, args=(order_a.pk,))
        t2 = threading.Thread(target=worker, args=(order_b.pk,))
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        self.assertEqual(sorted(outcomes), ["busy", "ok"])
        active_count = Order.objects.filter(
            courier_id=self.courier_1.pk,
            status__in=ACTIVE_COURIER_STATUSES,
        ).count()
        self.assertEqual(active_count, 1)

        # Direct DB check: PostgreSQL partial unique index `orders_order_one_active_per_courier`
        # rejects a second active order for the same courier with IntegrityError even if
        # application-level locks were bypassed.
        remaining_order = (
            order_b
            if Order.objects.get(pk=order_a.pk).courier_id == self.courier_1.pk
            else order_a
        )
        profile_1 = CourierProfile.objects.get(user=self.courier_1)
        now = timezone.now()
        with self.assertRaises(IntegrityError) as ctx:
            with transaction.atomic():
                Order.objects.filter(pk=remaining_order.pk).update(
                    status=OrderStatus.COURIER_ASSIGNED,
                    courier=profile_1,
                    courier_assigned_at=now,
                )
        self.assertIn("orders_order_one_active_per_courier", str(ctx.exception))

    def test_3_race_t6_accept_vs_t7_partner_cancel_and_t6_vs_t8_timeout(self) -> None:
        """Race T6 vs T7 and T6 vs T8: strictly one transition commits, state stays valid."""
        # Part A: T6 (courier accept) vs T7 (partner cancel in processing)
        order_t7 = self._make_processing_order()
        barrier_a = threading.Barrier(2)
        outcomes_a: dict[str, str] = {}
        lock_a = threading.Lock()

        def run_t6_a() -> None:
            try:
                barrier_a.wait(timeout=5)
                accept_order(order_t7.pk, self.courier_1)
                with lock_a:
                    outcomes_a["t6"] = "ok"
            except OrderUnavailable:
                with lock_a:
                    outcomes_a["t6"] = "unavailable"
            except BaseException as exc:  # pragma: no cover
                with lock_a:
                    outcomes_a["t6"] = f"unexpected:{type(exc).__name__}:{exc}"
            finally:
                connections.close_all()

        def run_t7_a() -> None:
            try:
                barrier_a.wait(timeout=5)
                # Note: if T6 commits first, partner cancel becomes T12 (still valid before pickup!),
                # so check T7 vs T6 atomicity: T6 & T7 cannot BOTH produce processing->* logs.
                log = cancel_order_by_partner(
                    order_t7.pk,
                    self.partner,
                    reason_text="Аварія на кухні",
                )
                with lock_a:
                    outcomes_a["partner"] = f"ok:T{log.code}"
            except InvalidTransition:
                with lock_a:
                    outcomes_a["partner"] = "invalid"
            except BaseException as exc:  # pragma: no cover
                with lock_a:
                    outcomes_a["partner"] = f"unexpected:{type(exc).__name__}:{exc}"
            finally:
                connections.close_all()

        ta1 = threading.Thread(target=run_t6_a)
        ta2 = threading.Thread(target=run_t7_a)
        ta1.start()
        ta2.start()
        ta1.join(timeout=10)
        ta2.join(timeout=10)

        order_t7.refresh_from_db()
        # Either T7 won first (T6 -> unavailable, 1 T7 log, 0 T6 logs),
        # OR T6 won first and partner subsequently executed T12 (1 T6 log + 1 T12 log, 0 T7 logs, courier cleared).
        t6_count = OrderStatusTransition.objects.filter(
            order=order_t7, code=Transition.COURIER_ACCEPT
        ).count()
        t7_count = OrderStatusTransition.objects.filter(
            order=order_t7, code=Transition.PARTNER_CANCEL_PROCESSING
        ).count()
        t12_count = OrderStatusTransition.objects.filter(
            order=order_t7, code=Transition.CANCEL_BEFORE_PICKUP
        ).count()

        self.assertEqual(order_t7.status, OrderStatus.CANCELLED)
        self.assertIsNone(order_t7.courier_id)
        if outcomes_a["t6"] == "unavailable":
            self.assertEqual(outcomes_a["partner"], "ok:T7")
            self.assertEqual((t6_count, t7_count, t12_count), (0, 1, 0))
        else:
            self.assertEqual(outcomes_a["t6"], "ok")
            self.assertEqual(outcomes_a["partner"], "ok:T12")
            self.assertEqual((t6_count, t7_count, t12_count), (1, 0, 1))

        # Part B: T6 (courier accept) vs T8 (courier search timeout) at the boundary instant
        timeout_min = PlatformSettings.load().courier_search_timeout_min
        confirmed_at = timezone.now() - timedelta(minutes=timeout_min)
        order_t8 = self._make_processing_order(confirmed_at=confirmed_at)
        t_just_before = confirmed_at + timedelta(minutes=timeout_min) - timedelta(seconds=1)
        t_just_after = confirmed_at + timedelta(minutes=timeout_min) + timedelta(seconds=1)

        barrier_b = threading.Barrier(2)
        outcomes_b: dict[str, str] = {}
        lock_b = threading.Lock()

        def run_t6_b() -> None:
            try:
                barrier_b.wait(timeout=5)
                accept_order(order_t8.pk, self.courier_2, now=t_just_before)
                with lock_b:
                    outcomes_b["t6"] = "ok"
            except OrderUnavailable:
                with lock_b:
                    outcomes_b["t6"] = "unavailable"
            except BaseException as exc:  # pragma: no cover
                with lock_b:
                    outcomes_b["t6"] = f"unexpected:{type(exc).__name__}:{exc}"
            finally:
                connections.close_all()

        def run_t8_b() -> None:
            try:
                barrier_b.wait(timeout=5)
                log = expire_order_if_overdue(order_t8.pk, now=t_just_after)
                with lock_b:
                    outcomes_b["t8"] = "ok" if log is not None else "noop"
            except BaseException as exc:  # pragma: no cover
                with lock_b:
                    outcomes_b["t8"] = f"unexpected:{type(exc).__name__}:{exc}"
            finally:
                connections.close_all()

        tb1 = threading.Thread(target=run_t6_b)
        tb2 = threading.Thread(target=run_t8_b)
        tb1.start()
        tb2.start()
        tb1.join(timeout=10)
        tb2.join(timeout=10)

        order_t8.refresh_from_db()
        b_t6_count = OrderStatusTransition.objects.filter(
            order=order_t8, code=Transition.COURIER_ACCEPT
        ).count()
        b_t8_count = OrderStatusTransition.objects.filter(
            order=order_t8, code=Transition.COURIER_SEARCH_TIMEOUT
        ).count()

        # Strictly one of T6 or T8 succeeded!
        self.assertEqual(b_t6_count + b_t8_count, 1)
        if b_t6_count == 1:
            self.assertEqual(outcomes_b, {"t6": "ok", "t8": "noop"})
            self.assertEqual(order_t8.status, OrderStatus.COURIER_ASSIGNED)
            self.assertEqual(order_t8.courier_id, self.courier_2.pk)
        else:
            self.assertEqual(outcomes_b, {"t6": "unavailable", "t8": "ok"})
            self.assertEqual(order_t8.status, OrderStatus.CANCELLED)
            self.assertIsNone(order_t8.courier_id)

    def test_4_race_t11_pickup_vs_t12_cancel_before_pickup(self) -> None:
        """Race T11 (courier pickup) vs T12 (partner cancel before pickup): strictly 1 wins."""
        order = self._make_processing_order()
        accept_order(order.pk, self.courier_1)
        mark_order_ready(order.pk, self.partner)

        barrier = threading.Barrier(2)
        outcomes: dict[str, str] = {}
        lock = threading.Lock()

        def run_t11() -> None:
            try:
                barrier.wait(timeout=5)
                pickup_order(order.pk, self.courier_1)
                with lock:
                    outcomes["t11"] = "ok"
            except InvalidTransition:
                with lock:
                    outcomes["t11"] = "invalid"
            except BaseException as exc:  # pragma: no cover
                with lock:
                    outcomes["t11"] = f"unexpected:{type(exc).__name__}:{exc}"
            finally:
                connections.close_all()

        def run_t12() -> None:
            try:
                barrier.wait(timeout=5)
                cancel_order_by_partner(
                    order.pk,
                    self.partner,
                    reason_text="Не можемо видати замовлення",
                )
                with lock:
                    outcomes["t12"] = "ok"
            except InvalidTransition:
                with lock:
                    outcomes["t12"] = "invalid"
            except BaseException as exc:  # pragma: no cover
                with lock:
                    outcomes["t12"] = f"unexpected:{type(exc).__name__}:{exc}"
            finally:
                connections.close_all()

        t1 = threading.Thread(target=run_t11)
        t2 = threading.Thread(target=run_t12)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        order.refresh_from_db()
        t11_count = OrderStatusTransition.objects.filter(
            order=order, code=Transition.COURIER_PICKUP
        ).count()
        t12_count = OrderStatusTransition.objects.filter(
            order=order, code=Transition.CANCEL_BEFORE_PICKUP
        ).count()

        self.assertEqual(t11_count + t12_count, 1)
        if t11_count == 1:
            self.assertEqual(outcomes, {"t11": "ok", "t12": "invalid"})
            self.assertEqual(order.status, OrderStatus.IN_DELIVERY)
            self.assertEqual(order.courier_id, self.courier_1.pk)
        else:
            self.assertEqual(outcomes, {"t11": "invalid", "t12": "ok"})
            self.assertEqual(order.status, OrderStatus.CANCELLED)
            self.assertIsNone(order.courier_id)

    def test_5_race_go_offline_vs_accept_order_never_leaves_offline_with_active_order(
        self,
    ) -> None:
        """Race Offline toggle vs Accept: `CourierProfile FOR UPDATE` guarantees invariant."""
        for round_idx in range(4):
            # Ensure courier starts online with no active order for each round
            CourierProfile.objects.filter(user=self.courier_1).update(is_online=True)
            order = self._make_processing_order()
            barrier = threading.Barrier(2)
            outcomes: dict[str, str] = {}
            lock = threading.Lock()

            def run_offline() -> None:
                try:
                    barrier.wait(timeout=5)
                    set_courier_online_status(self.courier_1, False)
                    with lock:
                        outcomes["offline"] = "ok"
                except CourierBusy:
                    with lock:
                        outcomes["offline"] = "busy"
                except BaseException as exc:  # pragma: no cover
                    with lock:
                        outcomes["offline"] = f"unexpected:{type(exc).__name__}:{exc}"
                finally:
                    connections.close_all()

            def run_accept() -> None:
                try:
                    barrier.wait(timeout=5)
                    accept_order(order.pk, self.courier_1)
                    with lock:
                        outcomes["accept"] = "ok"
                except ValidationFailed:
                    with lock:
                        outcomes["accept"] = "offline_rejected"
                except BaseException as exc:  # pragma: no cover
                    with lock:
                        outcomes["accept"] = f"unexpected:{type(exc).__name__}:{exc}"
                finally:
                    connections.close_all()

            t1 = threading.Thread(target=run_offline)
            t2 = threading.Thread(target=run_accept)
            t1.start()
            t2.start()
            t1.join(timeout=10)
            t2.join(timeout=10)

            profile = CourierProfile.objects.get(user=self.courier_1)
            order.refresh_from_db()
            has_active = Order.objects.filter(
                courier=profile, status__in=ACTIVE_COURIER_STATUSES
            ).exists()

            # Core invariant: NEVER offline while holding an active order!
            self.assertFalse(
                (not profile.is_online) and has_active,
                msg=f"Round {round_idx}: courier ended up offline with an active order!",
            )

            if outcomes.get("accept") == "ok":
                self.assertEqual(outcomes["offline"], "busy")
                self.assertTrue(profile.is_online)
                self.assertEqual(order.status, OrderStatus.COURIER_ASSIGNED)
                # Clean up active order before next round via partner cancel (T12)
                cancel_order_by_partner(
                    order.pk,
                    self.partner,
                    reason_text=f"Очищення раунду {round_idx}",
                )
            else:
                self.assertEqual(outcomes["offline"], "ok")
                self.assertEqual(outcomes["accept"], "offline_rejected")
                self.assertFalse(profile.is_online)
                self.assertEqual(order.status, OrderStatus.PROCESSING)
                self.assertIsNone(order.courier_id)
