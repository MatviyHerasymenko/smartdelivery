"""Courier operational services: Online/Offline state and delivery lifecycle actions.

Architectural & concurrency invariants (03_FSM_AND_FINANCE.md §§2, 3, 8):
1. ZERO direct `Order.status` mutations exist in this module. Every order state
   transition (T6, T10, T11, T13, T14) is delegated exclusively to `orders/services.py`
   so the single FSM engine and AST architectural guard remain intact.
2. Strict global lock order across the entire platform:
       CourierProfile -> Order -> ClientProfile
   - `set_courier_online_status` locks `CourierProfile FOR UPDATE` first, then checks
     for any active `Order` before allowing transition to Offline.
   - Because `accept_order` (via `orders.services.assign_courier_atomic`) ALSO starts by
     locking `CourierProfile FOR UPDATE`, a race between going offline and accepting an
     order is completely serialized: it is impossible to end up Offline with an active
     order, and deadlock cycles with partner/admin/client flows cannot form.
"""

from __future__ import annotations

from datetime import datetime

from django.db import transaction
from django.utils import timezone

from accounts.models import CourierProfile, User, UserRole
from core.exceptions import CourierBusy, DomainError
from orders.constants import ACTIVE_COURIER_STATUSES
from orders.models import Order, OrderStatusTransition
from orders.services import (
    assign_courier_atomic,
    complete_order_delivery,
    fail_order_delivery,
    mark_order_picked_up,
    release_courier,
)


def _assert_verified_courier(user: User) -> None:
    """Verify the actor is an authenticated, active, verified courier."""
    if (
        not user.is_authenticated
        or not user.is_active
        or user.role != UserRole.COURIER
        or not user.is_verified
    ):
        raise DomainError(
            "Дія доступна лише для верифікованого кур'єра.",
            code="forbidden",
            http_status=403,
        )


def set_courier_online_status(
    user: User,
    is_online: bool,
    *,
    now: datetime | None = None,
) -> CourierProfile:
    """Switch a verified courier between Online and Offline inside an atomic lock.

    Concurrency invariant:
    Acquires `CourierProfile FOR UPDATE` (first in the global lock order
    `CourierProfile -> Order -> ClientProfile`) so this operation serializes cleanly
    against concurrent `accept_order` calls. Switching to Offline while holding an
    active order (`courier_assigned` or `in_delivery`) is rejected with `CourierBusy`.
    """
    _assert_verified_courier(user)
    target_online = bool(is_online)

    with transaction.atomic():
        # Uses `no_key=True` (PostgreSQL `FOR NO KEY UPDATE`): fully serializes
        # concurrent courier mutations (offline vs accept) while staying compatible
        # with FK `FOR KEY SHARE` locks taken when partner/admin writes audit logs.
        profile = (
            CourierProfile.objects.select_for_update(no_key=True)
            .filter(user=user)
            .first()
        )
        if profile is None:
            raise DomainError(
                "Профіль кур'єра не знайдено.",
                code="forbidden",
                http_status=403,
            )

        if not target_online:
            has_active_order = Order.objects.filter(
                courier=profile,
                status__in=ACTIVE_COURIER_STATUSES,
            ).exists()
            if has_active_order:
                raise CourierBusy(
                    "Неможливо перейти в режим «Офлайн», поки у вас є активне замовлення."
                )

        if profile.is_online != target_online:
            profile.is_online = target_online
            profile.online_changed_at = now or timezone.now()
            profile.save(update_fields=["is_online", "online_changed_at"])

        return profile


def accept_order(
    order_id: int,
    user: User,
    *,
    now: datetime | None = None,
) -> OrderStatusTransition:
    """T6 (COURIER_ACCEPT): atomically accept an order from the self-dispatch queue.

    Delegates to `orders.services.assign_courier_atomic`, which enforces:
    - `CourierProfile FOR UPDATE` (first in lock order),
    - online / active / verified courier guards and single-active-order check,
    - cash-on-hand limit check for `cash` orders,
    - atomic conditional `UPDATE` (`status='processing' AND courier_id IS NULL
      AND confirmed_at > deadline`) backed by PostgreSQL partial unique index
      `orders_order_one_active_per_courier`.
    """
    _assert_verified_courier(user)
    return assign_courier_atomic(order_id, user, now=now)


def refuse_order(
    order_id: int,
    user: User,
    reason_text: str,
    *,
    now: datetime | None = None,
) -> OrderStatusTransition:
    """T10 (COURIER_RELEASE): courier refuses an assigned order before pickup.

    Delegates to `orders.services.release_courier` (`CourierProfile -> Order` lock
    order), preserving `ready_at` and `confirmed_at` and logging the previous courier.
    """
    _assert_verified_courier(user)
    return release_courier(order_id, user, reason_text, now=now)


def pickup_order(
    order_id: int,
    user: User,
    *,
    now: datetime | None = None,
) -> OrderStatusTransition:
    """T11 (COURIER_PICKUP): courier confirms pickup at the venue (requires `ready_at`).

    Delegates to `orders.services.mark_order_picked_up` (`CourierProfile -> Order`
    lock order).
    """
    _assert_verified_courier(user)
    return mark_order_picked_up(order_id, user, now=now)


def deliver_order(
    order_id: int,
    user: User,
    cash_received: bool = False,
    *,
    delivery_pin: str | None = None,
    require_pin: bool | None = None,
    now: datetime | None = None,
) -> OrderStatusTransition:
    """T13 (COURIER_DELIVER): courier confirms successful delivery to the client.

    For cash orders, `cash_received=True` is mandatory. When PIN confirmation is
    active, validates the 4-digit `delivery_pin` provided by the client. Delegates to
    `orders.services.complete_order_delivery` (`CourierProfile -> Order` lock order).
    """
    _assert_verified_courier(user)
    return complete_order_delivery(
        order_id,
        user,
        cash_received=cash_received,
        delivery_pin=delivery_pin,
        require_pin=require_pin,
        now=now,
    )


def fail_delivery(
    order_id: int,
    user: User,
    reason_code: str,
    reason_text: str = "",
    *,
    now: datetime | None = None,
) -> OrderStatusTransition:
    """T14 (COURIER_DELIVERY_FAILED): courier records a failed delivery attempt.

    Requires a valid failure `reason_code` (`client_unreachable`, `client_refused`,
    `wrong_address`, `other`) and mandatory `reason_text` when `reason_code='other'`.
    Delegates to `orders.services.fail_order_delivery`, which adheres strictly to
    `CourierProfile -> Order -> ClientProfile` lock ordering for cash orders.
    """
    _assert_verified_courier(user)
    return fail_order_delivery(
        order_id,
        user,
        reason_code,
        reason_text=reason_text,
        now=now,
    )
