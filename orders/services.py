"""Order finite state machine (15 transitions), timeouts, and ready-for-pickup service.

Implements docs/03_FSM_AND_FINANCE.md §§2–5 and §8 strictly:
- Exactly 15 allowed transitions matching TZ Table 4.1 (`TRANSITIONS`).
- Single transition engine `apply_transition()` enforcing transition validity,
  reason policy, deterministic payment_status updates, audit logging, and
  settlement/debt recording (`_on_order_settled` -> `finance.services`).
- Atomic courier assignment (`assign_courier_atomic`, T6) using `CourierProfile FOR UPDATE`
  plus conditional `UPDATE` inside a savepoint (`IntegrityError -> CourierBusy`).
- Strict global lock ordering (`CourierProfile -> Order -> ClientProfile`) so
  deadlock cycles are structurally impossible.
- All Order.status mutations in the entire project are confined to this module.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.utils import timezone

from accounts.models import ClientProfile, CourierProfile, User, UserRole
from catalog.models import Venue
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
    ACTIVE_COURIER_STATUSES,
    FAILURE_REASON_CODES,
    ActorRole,
    OrderStatus,
    PaymentMethod,
    PaymentStatus,
    ReasonCode,
    Transition,
)
from orders.models import Order, OrderStatusTransition

MAX_REASON_TEXT_LENGTH = 500
MAX_DELIVERY_PIN_ATTEMPTS = 5


def get_courier_search_deadline(
    order: Order,
    platform_settings: PlatformSettings,
) -> datetime | None:
    """Compute effective T8 courier-search timeout deadline for a `processing` order.

    Normally measured from `confirmed_at + courier_search_timeout_min`.
    When a courier released the order back to the queue (T10 / admin unassign),
    a grace window `last_courier_released_at + courier_requeue_grace_min` prevents
    an already-prepared order from expiring instantaneously on the next poll (C5/A10).
    """
    if order.confirmed_at is None:
        return None
    base_deadline = order.confirmed_at + timedelta(
        minutes=platform_settings.courier_search_timeout_min
    )
    if order.last_courier_released_at is not None and platform_settings.courier_requeue_grace_min > 0:
        requeue_deadline = order.last_courier_released_at + timedelta(
            minutes=platform_settings.courier_requeue_grace_min
        )
        return max(base_deadline, requeue_deadline)
    return base_deadline


def get_order_sla_info(
    order: Order,
    platform_settings: PlatformSettings,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Evaluate operational SLA delay warnings for `courier_assigned` and `in_delivery` (C5)."""
    current_time = now or timezone.now()
    if order.status == OrderStatus.COURIER_ASSIGNED and order.courier_assigned_at is not None:
        reference_time = (
            max(order.courier_assigned_at, order.ready_at)
            if order.ready_at is not None
            else order.courier_assigned_at
        )
        sla_deadline = reference_time + timedelta(
            minutes=platform_settings.courier_pickup_sla_min
        )
        if current_time > sla_deadline:
            overdue_min = max(1, int((current_time - sla_deadline).total_seconds() // 60))
            return {
                "is_sla_overdue": True,
                "sla_stage": "pickup",
                "sla_overdue_minutes": overdue_min,
                "sla_message": (
                    f"Затримка забору замовлення кур'єром (+{overdue_min} хв понад норму "
                    f"{platform_settings.courier_pickup_sla_min} хв)."
                ),
            }
    elif order.status == OrderStatus.IN_DELIVERY and order.picked_up_at is not None:
        sla_deadline = order.picked_up_at + timedelta(
            minutes=platform_settings.delivery_sla_min
        )
        if current_time > sla_deadline:
            overdue_min = max(1, int((current_time - sla_deadline).total_seconds() // 60))
            return {
                "is_sla_overdue": True,
                "sla_stage": "delivery",
                "sla_overdue_minutes": overdue_min,
                "sla_message": (
                    f"Затримка доставки (+{overdue_min} хв понад норму "
                    f"{platform_settings.delivery_sla_min} хв)."
                ),
            }
    return {
        "is_sla_overdue": False,
        "sla_stage": None,
        "sla_overdue_minutes": 0,
        "sla_message": "",
    }


def get_sla_overdue_orders_q(
    platform_settings: PlatformSettings,
    *,
    now: datetime | None = None,
) -> Q:
    """Return a Django Q filter matching orders currently overdue per `get_order_sla_info`.

    For `courier_assigned`, the pickup SLA clock starts at `max(courier_assigned_at, ready_at)`
    when `ready_at` is set, or at `courier_assigned_at` otherwise. Therefore an order is overdue
    iff `courier_assigned_at < pickup_cutoff` AND (`ready_at IS NULL` OR `ready_at < pickup_cutoff`).
    For `in_delivery`, the delivery SLA clock starts at `picked_up_at`.
    """
    current_time = now or timezone.now()
    pickup_cutoff = current_time - timedelta(minutes=platform_settings.courier_pickup_sla_min)
    delivery_cutoff = current_time - timedelta(minutes=platform_settings.delivery_sla_min)
    pickup_overdue_q = Q(
        status=OrderStatus.COURIER_ASSIGNED,
        courier_assigned_at__lt=pickup_cutoff,
    ) & (Q(ready_at__isnull=True) | Q(ready_at__lt=pickup_cutoff))
    delivery_overdue_q = Q(
        status=OrderStatus.IN_DELIVERY,
        picked_up_at__lt=delivery_cutoff,
    )
    return pickup_overdue_q | delivery_overdue_q


@dataclass(frozen=True)
class TransitionSpec:
    """Declarative rule for one of the 15 transitions in TZ Table 4.1."""

    code: int
    from_status: str
    to_status: str
    allowed_roles: frozenset[str]
    allowed_reason_codes: frozenset[str] | None = None
    reason_text_required: bool = False
    reason_text_required_for_codes: frozenset[str] = frozenset()


# Complete 15-transition FSM specification matching TZ Table 4.1 (no extra transitions).
TRANSITIONS: dict[int, TransitionSpec] = {
    Transition.PARTNER_CONFIRM: TransitionSpec(
        code=Transition.PARTNER_CONFIRM,
        from_status=OrderStatus.PENDING_PARTNER,
        to_status=OrderStatus.PROCESSING,
        allowed_roles=frozenset({ActorRole.PARTNER}),
    ),
    Transition.PARTNER_REJECT: TransitionSpec(
        code=Transition.PARTNER_REJECT,
        from_status=OrderStatus.PENDING_PARTNER,
        to_status=OrderStatus.CANCELLED,
        allowed_roles=frozenset({ActorRole.PARTNER}),
        allowed_reason_codes=frozenset({ReasonCode.PARTNER_REJECTED}),
        reason_text_required=True,
    ),
    Transition.CLIENT_CANCEL: TransitionSpec(
        code=Transition.CLIENT_CANCEL,
        from_status=OrderStatus.PENDING_PARTNER,
        to_status=OrderStatus.CANCELLED,
        allowed_roles=frozenset({ActorRole.CLIENT}),
        allowed_reason_codes=frozenset({ReasonCode.CLIENT_CANCELLED}),
        reason_text_required=False,
    ),
    Transition.PARTNER_TIMEOUT: TransitionSpec(
        code=Transition.PARTNER_TIMEOUT,
        from_status=OrderStatus.PENDING_PARTNER,
        to_status=OrderStatus.CANCELLED,
        allowed_roles=frozenset({ActorRole.SYSTEM}),
        allowed_reason_codes=frozenset({ReasonCode.PARTNER_TIMEOUT}),
        reason_text_required=False,
    ),
    Transition.ADMIN_CANCEL_PENDING: TransitionSpec(
        code=Transition.ADMIN_CANCEL_PENDING,
        from_status=OrderStatus.PENDING_PARTNER,
        to_status=OrderStatus.CANCELLED,
        allowed_roles=frozenset({ActorRole.ADMIN}),
        allowed_reason_codes=frozenset({ReasonCode.ADMIN_CANCELLED}),
        reason_text_required=True,
    ),
    Transition.COURIER_ACCEPT: TransitionSpec(
        code=Transition.COURIER_ACCEPT,
        from_status=OrderStatus.PROCESSING,
        to_status=OrderStatus.COURIER_ASSIGNED,
        allowed_roles=frozenset({ActorRole.COURIER}),
    ),
    Transition.PARTNER_CANCEL_PROCESSING: TransitionSpec(
        code=Transition.PARTNER_CANCEL_PROCESSING,
        from_status=OrderStatus.PROCESSING,
        to_status=OrderStatus.CANCELLED,
        allowed_roles=frozenset({ActorRole.PARTNER}),
        allowed_reason_codes=frozenset({ReasonCode.PARTNER_CANCELLED}),
        reason_text_required=True,
    ),
    Transition.COURIER_SEARCH_TIMEOUT: TransitionSpec(
        code=Transition.COURIER_SEARCH_TIMEOUT,
        from_status=OrderStatus.PROCESSING,
        to_status=OrderStatus.CANCELLED,
        allowed_roles=frozenset({ActorRole.SYSTEM}),
        allowed_reason_codes=frozenset({ReasonCode.COURIER_TIMEOUT}),
        reason_text_required=False,
    ),
    Transition.ADMIN_CANCEL_PROCESSING: TransitionSpec(
        code=Transition.ADMIN_CANCEL_PROCESSING,
        from_status=OrderStatus.PROCESSING,
        to_status=OrderStatus.CANCELLED,
        allowed_roles=frozenset({ActorRole.ADMIN}),
        allowed_reason_codes=frozenset({ReasonCode.ADMIN_CANCELLED}),
        reason_text_required=True,
    ),
    Transition.COURIER_RELEASE: TransitionSpec(
        code=Transition.COURIER_RELEASE,
        from_status=OrderStatus.COURIER_ASSIGNED,
        to_status=OrderStatus.PROCESSING,
        allowed_roles=frozenset({ActorRole.COURIER, ActorRole.ADMIN}),
        allowed_reason_codes=frozenset(
            {ReasonCode.COURIER_REFUSED, ReasonCode.ADMIN_REMOVED_COURIER}
        ),
        reason_text_required=True,
    ),
    Transition.COURIER_PICKUP: TransitionSpec(
        code=Transition.COURIER_PICKUP,
        from_status=OrderStatus.COURIER_ASSIGNED,
        to_status=OrderStatus.IN_DELIVERY,
        allowed_roles=frozenset({ActorRole.COURIER}),
    ),
    Transition.CANCEL_BEFORE_PICKUP: TransitionSpec(
        code=Transition.CANCEL_BEFORE_PICKUP,
        from_status=OrderStatus.COURIER_ASSIGNED,
        to_status=OrderStatus.CANCELLED,
        allowed_roles=frozenset({ActorRole.PARTNER, ActorRole.ADMIN}),
        allowed_reason_codes=frozenset(
            {ReasonCode.PARTNER_CANCELLED, ReasonCode.ADMIN_CANCELLED}
        ),
        reason_text_required=True,
    ),
    Transition.COURIER_DELIVER: TransitionSpec(
        code=Transition.COURIER_DELIVER,
        from_status=OrderStatus.IN_DELIVERY,
        to_status=OrderStatus.DELIVERED,
        allowed_roles=frozenset({ActorRole.COURIER}),
    ),
    Transition.COURIER_DELIVERY_FAILED: TransitionSpec(
        code=Transition.COURIER_DELIVERY_FAILED,
        from_status=OrderStatus.IN_DELIVERY,
        to_status=OrderStatus.DELIVERY_FAILED,
        allowed_roles=frozenset({ActorRole.COURIER}),
        allowed_reason_codes=FAILURE_REASON_CODES,
        reason_text_required=False,
        reason_text_required_for_codes=frozenset({ReasonCode.OTHER}),
    ),
    Transition.ADMIN_CANCEL_IN_DELIVERY: TransitionSpec(
        code=Transition.ADMIN_CANCEL_IN_DELIVERY,
        from_status=OrderStatus.IN_DELIVERY,
        to_status=OrderStatus.CANCELLED,
        allowed_roles=frozenset({ActorRole.ADMIN}),
        allowed_reason_codes=frozenset({ReasonCode.ADMIN_CANCELLED}),
        reason_text_required=True,
    ),
}

# The triple (from_status, to_status, actor_role) uniquely identifies the transition code
# across all 17 allowed tuples in TZ Table 4.1.
_TRANSITION_LOOKUP: dict[tuple[str, str, str], TransitionSpec] = {
    (spec.from_status, spec.to_status, role): spec
    for spec in TRANSITIONS.values()
    for role in spec.allowed_roles
}


# ---------------------------------------------------------------------------
# Stage 6 Finance Integration Hooks
# ---------------------------------------------------------------------------


def _get_courier_cash_on_hand(profile: CourierProfile) -> Decimal:
    """Return courier's current cash on hand via `finance.selectors`."""
    from finance.selectors import get_courier_cash_on_hand

    return get_courier_cash_on_hand(profile)


def _on_order_settled(order: Order, actor: User) -> None:
    """Run financial settlement (T13/T14) and open client debt (T14 cash) atomically."""
    from finance.services import open_client_debt, settle_order

    settle_order(order, actor)
    if (
        order.status == OrderStatus.DELIVERY_FAILED
        and order.payment_method == PaymentMethod.CASH
    ):
        open_client_debt(order)


# ---------------------------------------------------------------------------
# Internal Helpers & Validation
# ---------------------------------------------------------------------------


def _default_reason_code(spec: TransitionSpec, actor_role: str) -> str | None:
    """Resolve deterministic reason_code for transitions with role-bound reasons."""
    if spec.allowed_reason_codes is None:
        return None
    if len(spec.allowed_reason_codes) == 1:
        return next(iter(spec.allowed_reason_codes))
    if spec.code == Transition.COURIER_RELEASE:
        return (
            ReasonCode.COURIER_REFUSED
            if actor_role == ActorRole.COURIER
            else ReasonCode.ADMIN_REMOVED_COURIER
        )
    if spec.code == Transition.CANCEL_BEFORE_PICKUP:
        return (
            ReasonCode.PARTNER_CANCELLED
            if actor_role == ActorRole.PARTNER
            else ReasonCode.ADMIN_CANCELLED
        )
    return None


def _validate_reason(
    spec: TransitionSpec,
    actor_role: str,
    reason_code: str | None,
    reason_text: str,
) -> tuple[str | None, str]:
    """Validate and normalize transition reason_code and reason_text."""
    cleaned_text = (reason_text or "").strip()
    if len(cleaned_text) > MAX_REASON_TEXT_LENGTH:
        raise ValidationFailed(
            f"Коментар причини не повинен перевищувати {MAX_REASON_TEXT_LENGTH} символів."
        )

    if spec.allowed_reason_codes is None:
        if reason_code is not None:
            raise ValidationFailed("Для цього переходу код причини не передбачений.")
        return None, cleaned_text

    resolved_code = reason_code or _default_reason_code(spec, actor_role)
    if not resolved_code or resolved_code not in spec.allowed_reason_codes:
        raise ValidationFailed("Вкажіть коректну причину операції.")

    # Enforce strict role-to-reason correspondence for dual-role transitions T10 & T12.
    if spec.code == Transition.COURIER_RELEASE:
        expected = _default_reason_code(spec, actor_role)
        if resolved_code != expected:
            raise ValidationFailed("Код причини не відповідає ролі ініціатора.")
    elif spec.code == Transition.CANCEL_BEFORE_PICKUP:
        expected = _default_reason_code(spec, actor_role)
        if resolved_code != expected:
            raise ValidationFailed("Код причини не відповідає ролі ініціатора.")

    if spec.reason_text_required and not cleaned_text:
        raise ValidationFailed("Необхідно вказати причину операції.")

    if resolved_code in spec.reason_text_required_for_codes and not cleaned_text:
        raise ValidationFailed("Для причини «Інша причина» коментар є обов'язковим.")

    return resolved_code, cleaned_text


def _assert_partner_user(user: User) -> Venue:
    """Verify active verified partner and return their Venue (or raise 403)."""
    if (
        not user.is_authenticated
        or not user.is_active
        or user.role != UserRole.PARTNER
        or not user.is_verified
    ):
        raise DomainError(
            "Дія доступна лише для верифікованого партнера.",
            code="forbidden",
            http_status=403,
        )
    venue = Venue.objects.filter(owner=user).first()
    if venue is None:
        raise DomainError(
            "Для вашого облікового запису не налаштовано заклад.",
            code="forbidden",
            http_status=403,
        )
    return venue


def _assert_client_user(user: User) -> None:
    if not user.is_authenticated or not user.is_active or user.role != UserRole.CLIENT:
        raise DomainError(
            "Дія доступна лише для активного клієнта.",
            code="forbidden",
            http_status=403,
        )


def _assert_admin_user(user: User) -> None:
    if not user.is_authenticated or not user.is_active or user.role != UserRole.ADMIN:
        raise DomainError(
            "Дія доступна лише для адміністратора.",
            code="forbidden",
            http_status=403,
        )


def _lock_courier_profile(user: User) -> CourierProfile:
    """Verify courier account and acquire CourierProfile FOR NO KEY UPDATE (first in lock order).

    Uses `no_key=True` (`SELECT ... FOR NO KEY UPDATE` in PostgreSQL) because
    `CourierProfile`'s primary key (`user_id`) is never mutated and rows are never
    deleted: this preserves full mutual exclusion between all courier operations
    while remaining compatible with PostgreSQL's implicit FK `FOR KEY SHARE` lock
    acquired when T10/T12/T15 inserts `OrderStatusTransition(courier_id=...)`
    after locking `Order` (eliminating T11 vs T12 deadlocks).
    """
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
    return profile


def _lock_order(order_id: int) -> Order:
    """Acquire Order FOR UPDATE inside an active transaction (locks only orders_order)."""
    order = Order.objects.select_for_update().filter(pk=order_id).first()
    if order is None:
        raise OrderUnavailable("Замовлення не знайдено.")
    return order


def _lock_order_for_partner(order_id: int, user: User) -> Order:
    venue = _assert_partner_user(user)
    order = _lock_order(order_id)
    if order.venue_id != venue.pk:
        raise DomainError(
            "Недостатньо прав для роботи з чужим замовленням.",
            code="forbidden",
            http_status=403,
        )
    return order


def _assert_courier_owns_order(order: Order, profile: CourierProfile) -> None:
    """Reject attempts by a courier to mutate an order assigned to someone else."""
    if order.courier_id is not None and order.courier_id != profile.pk:
        raise DomainError(
            "Це замовлення виконує інший кур'єр.",
            code="forbidden",
            http_status=403,
        )


# ---------------------------------------------------------------------------
# Core FSM Engine
# ---------------------------------------------------------------------------


def apply_transition(
    order: Order,
    *,
    to_status: str,
    actor: User | None,
    actor_role: str,
    reason_code: str | None = None,
    reason_text: str = "",
    now: datetime | None = None,
) -> OrderStatusTransition:
    """Execute a validated FSM transition on a locked Order and append an audit log row.

    Preconditions:
    - Caller MUST hold an open `transaction.atomic()` block and `order` MUST already
      be locked with `select_for_update()` (except T6 which uses conditional UPDATE
      in `assign_courier_atomic`).

    Responsibilities:
    1. Look up `(order.status, to_status, actor_role)` in the 15-rule `TRANSITIONS` table;
       any unlisted combination raises `InvalidTransition` without touching the DB.
    2. Validate actor consistency (`system` <-> `actor is None`) and reason rules.
    3. Mutate status, timestamps, courier assignment, deterministic `payment_status`,
       and outcome fields strictly per 03_FSM_AND_FINANCE.md §§2 and 5.
    4. Persist `Order` and append an immutable `OrderStatusTransition` audit entry.
    5. Run settlement side effect hook `_on_order_settled` for T13 and T14.
    """
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("apply_transition() must be called inside transaction.atomic().")

    from_status = order.status
    spec = _TRANSITION_LOOKUP.get((from_status, to_status, actor_role))
    if spec is None:
        raise InvalidTransition(
            f"Перехід зі статусу «{order.get_status_display()}» неможливий для цієї дії."
        )

    if spec.code == Transition.COURIER_ACCEPT:
        raise InvalidTransition(
            "Прийняття замовлення кур'єром має виконуватись через assign_courier_atomic()."
        )

    if actor_role == ActorRole.SYSTEM:
        if actor is not None:
            raise ValidationFailed("Системний перехід не може мати ініціатора-користувача.")
    else:
        if actor is None:
            raise ValidationFailed("Для несистемного переходу потрібен ініціатор.")

    resolved_reason_code, cleaned_reason_text = _validate_reason(
        spec,
        actor_role,
        reason_code,
        reason_text,
    )

    current_time = now or timezone.now()
    previous_courier_id = order.courier_id
    update_fields: list[str] = ["status", "updated_at"]

    # Apply transition-specific guards and field mutations.
    if spec.code == Transition.PARTNER_CONFIRM:
        # T1: pending_partner -> processing
        order.status = OrderStatus.PROCESSING
        order.confirmed_at = current_time
        update_fields.append("confirmed_at")
        if order.estimated_prep_minutes is not None:
            update_fields.append("estimated_prep_minutes")

    elif spec.code == Transition.COURIER_RELEASE:
        # T10: courier_assigned -> processing
        # Keep ready_at and confirmed_at untouched; record release timestamp for grace window.
        order.status = OrderStatus.PROCESSING
        order.courier = None
        order.courier_assigned_at = None
        order.last_courier_released_at = current_time
        update_fields.extend(["courier", "courier_assigned_at", "last_courier_released_at"])

    elif spec.code == Transition.COURIER_PICKUP:
        # T11: courier_assigned -> in_delivery (requires venue's ready_at mark)
        if order.ready_at is None:
            raise InvalidTransition(
                "Неможливо забрати замовлення: заклад ще не позначив його готовим до видачі."
            )
        order.status = OrderStatus.IN_DELIVERY
        order.picked_up_at = current_time
        update_fields.append("picked_up_at")

    elif spec.code == Transition.COURIER_DELIVER:
        # T13: in_delivery -> delivered
        order.status = OrderStatus.DELIVERED
        order.closed_at = current_time
        order.closed_by_role = actor_role
        order.closed_by = actor
        update_fields.extend(["closed_at", "closed_by_role", "closed_by"])
        # Cash becomes paid upon confirmed collection; card stays paid.
        if order.payment_method == PaymentMethod.CASH:
            order.payment_status = PaymentStatus.PAID
            update_fields.append("payment_status")

    elif spec.code == Transition.COURIER_DELIVERY_FAILED:
        # T14: in_delivery -> delivery_failed
        order.status = OrderStatus.DELIVERY_FAILED
        order.closed_at = current_time
        order.closed_by_role = actor_role
        order.closed_by = actor
        order.outcome_reason_code = resolved_reason_code
        order.outcome_reason_text = cleaned_reason_text
        update_fields.extend(
            [
                "closed_at",
                "closed_by_role",
                "closed_by",
                "outcome_reason_code",
                "outcome_reason_text",
            ]
        )
        # Cash becomes unpaid (triggers ClientDebt in Stage 6); card stays paid (no refund).
        if order.payment_method == PaymentMethod.CASH:
            order.payment_status = PaymentStatus.UNPAID
            update_fields.append("payment_status")

    else:
        # Cancellation transitions: T2, T3, T4, T5, T7, T8, T9, T12, T15.
        order.status = OrderStatus.CANCELLED
        order.closed_at = current_time
        order.closed_by_role = actor_role
        order.closed_by = actor
        order.outcome_reason_code = resolved_reason_code
        order.outcome_reason_text = cleaned_reason_text
        update_fields.extend(
            [
                "closed_at",
                "closed_by_role",
                "closed_by",
                "outcome_reason_code",
                "outcome_reason_text",
            ]
        )
        # Card payment is demonstratively refunded on any cancellation; cash remains pending.
        if order.payment_method == PaymentMethod.CARD:
            order.payment_status = PaymentStatus.REFUNDED
            update_fields.append("payment_status")
        # T12 (CANCEL_BEFORE_PICKUP) and T15 (ADMIN_CANCEL_IN_DELIVERY) must clear BOTH
        # courier_id and courier_assigned_at to satisfy DB CHECK constraints and free courier.
        if order.courier_id is not None or order.courier_assigned_at is not None:
            order.courier = None
            order.courier_assigned_at = None
            update_fields.extend(["courier", "courier_assigned_at"])

    order.save(update_fields=update_fields)

    # Record immutable audit transition entry (preserving previous courier on T10/T12/T15).
    transition_log = OrderStatusTransition.objects.create(
        order=order,
        code=spec.code,
        from_status=from_status,
        to_status=order.status,
        actor_role=actor_role,
        actor=actor,
        courier_id=previous_courier_id or order.courier_id,
        reason_code=resolved_reason_code,
        reason_text=cleaned_reason_text,
    )

    # Invoke isolated settlement hook for T13 and T14 (never for cancellations including T15).
    if spec.code in (Transition.COURIER_DELIVER, Transition.COURIER_DELIVERY_FAILED):
        assert actor is not None
        _on_order_settled(order, actor)

    return transition_log


# ---------------------------------------------------------------------------
# Public Service Functions (15 Transitions + Ready Mark + Timeouts)
# ---------------------------------------------------------------------------


def confirm_order(
    order_id: int,
    user: User,
    *,
    estimated_prep_minutes: int | None = None,
    now: datetime | None = None,
) -> OrderStatusTransition:
    """T1 (PARTNER_CONFIRM): partner confirms an incoming order with optional prep time estimate.

    Critical timeout invariant (03_FSM_AND_FINANCE.md §2):
    If `partner_confirm_timeout_min` has already elapsed, transition T4 is committed
    inside its own `transaction.atomic()` block and `OrderUnavailable` is raised ONLY
    after exiting the transaction so the exception never rolls back T4.
    """
    timed_out = False

    parsed_prep: int | None = None
    if estimated_prep_minutes is not None and str(estimated_prep_minutes).strip() != "":
        if isinstance(estimated_prep_minutes, bool):
            raise ValidationFailed("Орієнтовний час приготування має бути цілим числом від 5 до 240 хв.")
        try:
            parsed_prep = int(estimated_prep_minutes)
        except (TypeError, ValueError) as exc:
            raise ValidationFailed(
                "Орієнтовний час приготування має бути цілим числом від 5 до 240 хв."
            ) from exc
        if parsed_prep < 5 or parsed_prep > 240:
            raise ValidationFailed(
                "Орієнтовний час приготування повинен бути в межах від 5 до 240 хвилин."
            )

    with transaction.atomic():
        order = _lock_order_for_partner(order_id, user)
        current_time = now or timezone.now()

        if order.status == OrderStatus.PENDING_PARTNER:
            platform_settings = PlatformSettings.load()
            deadline = order.created_at + timedelta(
                minutes=platform_settings.partner_confirm_timeout_min
            )
            if current_time >= deadline:
                apply_transition(
                    order,
                    to_status=OrderStatus.CANCELLED,
                    actor=None,
                    actor_role=ActorRole.SYSTEM,
                    reason_code=ReasonCode.PARTNER_TIMEOUT,
                    reason_text=ReasonCode.PARTNER_TIMEOUT.label,
                    now=current_time,
                )
                timed_out = True
            else:
                if parsed_prep is None:
                    venue_prep = (
                        Venue.objects.filter(pk=order.venue_id)
                        .values_list("default_prep_minutes", flat=True)
                        .first()
                    )
                    parsed_prep = venue_prep or 25
                order.estimated_prep_minutes = parsed_prep
                return apply_transition(
                    order,
                    to_status=OrderStatus.PROCESSING,
                    actor=user,
                    actor_role=ActorRole.PARTNER,
                    now=current_time,
                )
        else:
            # Non-pending status: delegate to engine to raise consistent InvalidTransition.
            return apply_transition(
                order,
                to_status=OrderStatus.PROCESSING,
                actor=user,
                actor_role=ActorRole.PARTNER,
                now=current_time,
            )

    if timed_out:
        raise OrderUnavailable(
            "Час підтвердження замовлення минув. Замовлення автоматично скасовано."
        )
    raise AssertionError("Unreachable branch in confirm_order().")


def reject_order(
    order_id: int,
    user: User,
    reason_text: str,
    *,
    now: datetime | None = None,
) -> OrderStatusTransition:
    """T2 (PARTNER_REJECT): partner rejects a pending_partner order with mandatory reason."""
    with transaction.atomic():
        order = _lock_order_for_partner(order_id, user)
        if order.status != OrderStatus.PENDING_PARTNER:
            raise InvalidTransition(
                "Відхилити замовлення можна лише до його підтвердження."
            )
        return apply_transition(
            order,
            to_status=OrderStatus.CANCELLED,
            actor=user,
            actor_role=ActorRole.PARTNER,
            reason_code=ReasonCode.PARTNER_REJECTED,
            reason_text=reason_text,
            now=now,
        )


def cancel_order_by_client(
    order_id: int,
    user: User,
    reason_text: str = "",
    *,
    now: datetime | None = None,
) -> OrderStatusTransition:
    """T3 (CLIENT_CANCEL): client cancels their own order before partner confirmation."""
    _assert_client_user(user)
    with transaction.atomic():
        order = _lock_order(order_id)
        if order.client_id != user.pk:
            raise DomainError(
                "Недостатньо прав для скасування чужого замовлення.",
                code="forbidden",
                http_status=403,
            )
        return apply_transition(
            order,
            to_status=OrderStatus.CANCELLED,
            actor=user,
            actor_role=ActorRole.CLIENT,
            reason_code=ReasonCode.CLIENT_CANCELLED,
            reason_text=reason_text,
            now=now,
        )


def expire_order_if_overdue(
    order_id: int,
    *,
    now: datetime | None = None,
    skip_locked: bool = False,
) -> OrderStatusTransition | None:
    """T4 (PARTNER_TIMEOUT) / T8 (COURIER_SEARCH_TIMEOUT): expire one overdue order.

    Reads live timeout settings from `PlatformSettings`.
    Courier search timeout is measured strictly from `confirmed_at` (T10 does not reset it).
    When `skip_locked=True`, rows currently locked by another transaction are skipped safely.
    """
    with transaction.atomic():
        order = (
            Order.objects.select_for_update(skip_locked=skip_locked)
            .filter(pk=order_id)
            .first()
        )
        if order is None:
            return None

        platform_settings = PlatformSettings.load()
        current_time = now or timezone.now()

        if order.status == OrderStatus.PENDING_PARTNER:
            deadline = order.created_at + timedelta(
                minutes=platform_settings.partner_confirm_timeout_min
            )
            if current_time >= deadline:
                return apply_transition(
                    order,
                    to_status=OrderStatus.CANCELLED,
                    actor=None,
                    actor_role=ActorRole.SYSTEM,
                    reason_code=ReasonCode.PARTNER_TIMEOUT,
                    reason_text=ReasonCode.PARTNER_TIMEOUT.label,
                    now=current_time,
                )
            return None

        if (
            order.status == OrderStatus.PROCESSING
            and order.courier_id is None
            and order.confirmed_at is not None
        ):
            deadline = get_courier_search_deadline(order, platform_settings)
            if deadline is not None and current_time >= deadline:
                return apply_transition(
                    order,
                    to_status=OrderStatus.CANCELLED,
                    actor=None,
                    actor_role=ActorRole.SYSTEM,
                    reason_code=ReasonCode.COURIER_TIMEOUT,
                    reason_text=ReasonCode.COURIER_TIMEOUT.label,
                    now=current_time,
                )
            return None

        return None


def process_all_overdue_orders(
    *,
    venue_id: int | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """Scan partial-indexed overdue candidates and cancel each in its own atomic tx.

    Uses `select_for_update(skip_locked=True)` per candidate so concurrent runs
    (e.g. overlapping cron ticks or simultaneous partner polling) never block each
    other or duplicate transitions.
    """
    platform_settings = PlatformSettings.load()
    current_time = now or timezone.now()
    partner_deadline = current_time - timedelta(
        minutes=platform_settings.partner_confirm_timeout_min
    )
    courier_deadline = current_time - timedelta(
        minutes=platform_settings.courier_search_timeout_min
    )
    requeue_deadline = current_time - timedelta(
        minutes=platform_settings.courier_requeue_grace_min
    )

    pending_qs = Order.objects.filter(
        status=OrderStatus.PENDING_PARTNER,
        created_at__lte=partner_deadline,
    )
    processing_qs = Order.objects.filter(
        status=OrderStatus.PROCESSING,
        courier__isnull=True,
        confirmed_at__lte=courier_deadline,
    ).filter(
        Q(last_courier_released_at__isnull=True)
        | Q(last_courier_released_at__lte=requeue_deadline)
    )
    if venue_id is not None:
        pending_qs = pending_qs.filter(venue_id=venue_id)
        processing_qs = processing_qs.filter(venue_id=venue_id)

    pending_ids = list(pending_qs.values_list("id", flat=True))
    processing_ids = list(processing_qs.values_list("id", flat=True))

    partner_cancelled = 0
    courier_cancelled = 0

    for oid in pending_ids:
        log = expire_order_if_overdue(oid, now=current_time, skip_locked=True)
        if log is not None and log.code == Transition.PARTNER_TIMEOUT:
            partner_cancelled += 1

    for oid in processing_ids:
        log = expire_order_if_overdue(oid, now=current_time, skip_locked=True)
        if log is not None and log.code == Transition.COURIER_SEARCH_TIMEOUT:
            courier_cancelled += 1

    return {
        "partner_timeout": partner_cancelled,
        "courier_timeout": courier_cancelled,
        "total": partner_cancelled + courier_cancelled,
    }


def admin_cancel_order(
    order_id: int,
    user: User,
    reason_text: str,
    *,
    now: datetime | None = None,
) -> OrderStatusTransition:
    """T5 / T9 / T12 / T15: administrator force-cancels any non-final order with reason.

    Admin never locks CourierProfile (prevents deadlocks with courier flows).
    In T12 and T15 both `courier_id` and `courier_assigned_at` are cleared and no
    financial settlement is created.
    """
    _assert_admin_user(user)
    with transaction.atomic():
        order = _lock_order(order_id)
        return apply_transition(
            order,
            to_status=OrderStatus.CANCELLED,
            actor=user,
            actor_role=ActorRole.ADMIN,
            reason_code=ReasonCode.ADMIN_CANCELLED,
            reason_text=reason_text,
            now=now,
        )


def assign_courier_atomic(
    order_id: int,
    user: User,
    *,
    now: datetime | None = None,
) -> OrderStatusTransition:
    """T6 (COURIER_ACCEPT): concurrency-safe self-dispatch acceptance (03_FSM §3).

    Concurrency guarantees:
    1. `CourierProfile FOR UPDATE` serializes concurrent actions of THIS courier
       (two tabs accepting two orders, or going offline vs accepting).
    2. Atomic conditional `UPDATE orders_order ... WHERE id=:id AND status='processing'
       AND courier_id IS NULL AND confirmed_at > :deadline`: under PostgreSQL READ COMMITTED
       (EvalPlanQual), if two couriers race for the same order, the second waits for the
       first commit, re-evaluates WHERE against the updated row, sees 0 matching rows,
       and raises `OrderUnavailable`.
    3. Partial unique index `orders_order_one_active_per_courier` is the DB-level last
       line of defense, caught via savepoint `IntegrityError -> CourierBusy`.
    """
    with transaction.atomic():
        profile = _lock_courier_profile(user)

        if not profile.is_online:
            raise ValidationFailed(
                "Щоб приймати замовлення, перейдіть у статус «Онлайн»."
            )

        if Order.objects.filter(
            courier=profile,
            status__in=ACTIVE_COURIER_STATUSES,
        ).exists():
            raise CourierBusy()

        order_meta = (
            Order.objects.only("id", "payment_method", "status")
            .filter(pk=order_id)
            .first()
        )
        if order_meta is None:
            raise OrderUnavailable("Замовлення не знайдено або воно недоступне.")

        platform_settings = PlatformSettings.load()
        if order_meta.payment_method == PaymentMethod.CASH:
            if _get_courier_cash_on_hand(profile) >= platform_settings.courier_cash_limit:
                raise CashLimitReached()

        current_time = now or timezone.now()
        courier_deadline = current_time - timedelta(
            minutes=platform_settings.courier_search_timeout_min
        )
        requeue_deadline = current_time - timedelta(
            minutes=platform_settings.courier_requeue_grace_min
        )
        not_expired_q = Q(confirmed_at__gt=courier_deadline)
        if platform_settings.courier_requeue_grace_min > 0:
            not_expired_q |= Q(last_courier_released_at__gt=requeue_deadline)

        try:
            with transaction.atomic():
                updated = (
                    Order.objects.filter(
                        pk=order_id,
                        status=OrderStatus.PROCESSING,
                        courier__isnull=True,
                    )
                    .filter(not_expired_q)
                    .update(
                        status=OrderStatus.COURIER_ASSIGNED,
                        courier=profile,
                        courier_assigned_at=current_time,
                        updated_at=current_time,
                    )
                )
        except IntegrityError as exc:
            raise CourierBusy() from exc

        if updated == 0:
            raise OrderUnavailable(
                "Замовлення вже прийняв інший кур'єр або воно недоступне."
            )

        return OrderStatusTransition.objects.create(
            order_id=order_id,
            code=Transition.COURIER_ACCEPT,
            from_status=OrderStatus.PROCESSING,
            to_status=OrderStatus.COURIER_ASSIGNED,
            actor_role=ActorRole.COURIER,
            actor=user,
            courier=profile,
        )


def cancel_order_by_partner(
    order_id: int,
    user: User,
    reason_text: str,
    *,
    now: datetime | None = None,
) -> OrderStatusTransition:
    """T7 / T12: partner cancels an order before courier pickup with mandatory reason."""
    with transaction.atomic():
        order = _lock_order_for_partner(order_id, user)
        if order.status not in {OrderStatus.PROCESSING, OrderStatus.COURIER_ASSIGNED}:
            raise InvalidTransition(
                "Скасувати замовлення закладом можна лише до його забору кур'єром."
            )
        return apply_transition(
            order,
            to_status=OrderStatus.CANCELLED,
            actor=user,
            actor_role=ActorRole.PARTNER,
            reason_code=ReasonCode.PARTNER_CANCELLED,
            reason_text=reason_text,
            now=now,
        )


def release_courier(
    order_id: int,
    user: User,
    reason_text: str,
    *,
    now: datetime | None = None,
) -> OrderStatusTransition:
    """T10 (COURIER_RELEASE): return a courier_assigned order back to the queue.

    - Preserves `ready_at` and `confirmed_at` (search timeout clock does NOT reset).
    - Records the previous courier in `OrderStatusTransition.courier`.
    - Lock order: courier acquires `CourierProfile -> Order`; admin locks `Order` only.
    """
    if not user.is_authenticated or not user.is_active:
        raise DomainError(
            "Недостатньо прав для виконання цієї дії.",
            code="forbidden",
            http_status=403,
        )

    if user.role == UserRole.COURIER:
        with transaction.atomic():
            profile = _lock_courier_profile(user)
            order = _lock_order(order_id)
            _assert_courier_owns_order(order, profile)
            if order.status != OrderStatus.COURIER_ASSIGNED:
                raise InvalidTransition(
                    "Відмовитись від замовлення можна лише до його забору в закладі."
                )
            return apply_transition(
                order,
                to_status=OrderStatus.PROCESSING,
                actor=user,
                actor_role=ActorRole.COURIER,
                reason_code=ReasonCode.COURIER_REFUSED,
                reason_text=reason_text,
                now=now,
            )

    if user.role == UserRole.ADMIN:
        with transaction.atomic():
            order = _lock_order(order_id)
            return apply_transition(
                order,
                to_status=OrderStatus.PROCESSING,
                actor=user,
                actor_role=ActorRole.ADMIN,
                reason_code=ReasonCode.ADMIN_REMOVED_COURIER,
                reason_text=reason_text,
                now=now,
            )

    raise DomainError(
        "Повернути замовлення в чергу може лише призначений кур'єр або адміністратор.",
        code="forbidden",
        http_status=403,
    )


def admin_remove_courier(
    order_id: int,
    user: User,
    reason_text: str,
    *,
    now: datetime | None = None,
) -> OrderStatusTransition:
    """Admin entry point for T10 (removes assigned courier before pickup)."""
    _assert_admin_user(user)
    return release_courier(order_id, user, reason_text, now=now)


def mark_order_picked_up(
    order_id: int,
    user: User,
    *,
    now: datetime | None = None,
) -> OrderStatusTransition:
    """T11 (COURIER_PICKUP): assigned courier picks up a ready order at the venue."""
    with transaction.atomic():
        profile = _lock_courier_profile(user)
        order = _lock_order(order_id)
        _assert_courier_owns_order(order, profile)
        return apply_transition(
            order,
            to_status=OrderStatus.IN_DELIVERY,
            actor=user,
            actor_role=ActorRole.COURIER,
            now=now,
        )


def complete_order_delivery(
    order_id: int,
    user: User,
    *,
    cash_received: bool = False,
    delivery_pin: str | None = None,
    require_pin: bool | None = None,
    now: datetime | None = None,
) -> OrderStatusTransition:
    """T13 (COURIER_DELIVER): assigned courier completes delivery.

    - For cash orders `cash_received=True` is mandatory (explicit courier confirmation).
    - When `require_pin=True` (all HTTP courier deliveries when PlatformSettings.require_delivery_pin
      is enabled) or `delivery_pin` is supplied, validates the 4-digit client delivery PIN.
    - Failed PIN attempts are persisted atomically outside the rolled-back transition block
      with a strict brute-force limit (`MAX_DELIVERY_PIN_ATTEMPTS = 5`).
    """
    should_check_pin = bool(require_pin) or (delivery_pin is not None)
    pin_mismatch = False
    remaining_attempts = 0

    with transaction.atomic():
        profile = _lock_courier_profile(user)
        order = _lock_order(order_id)
        _assert_courier_owns_order(order, profile)
        if order.status != OrderStatus.IN_DELIVERY:
            raise InvalidTransition(
                "Підтвердити доставку можна лише для замовлення у статусі «В дорозі»."
            )
        if order.payment_method == PaymentMethod.CASH and cash_received is not True:
            raise ValidationFailed(
                "Для готівкового замовлення необхідно підтвердити отримання оплати від клієнта."
            )

        if should_check_pin:
            if order.delivery_pin_attempts >= MAX_DELIVERY_PIN_ATTEMPTS:
                raise ValidationFailed(
                    f"Перевищено ліміт спроб введення PIN-коду ({MAX_DELIVERY_PIN_ATTEMPTS} із "
                    f"{MAX_DELIVERY_PIN_ATTEMPTS}). Створіть звернення до підтримки."
                )
            cleaned_pin = (delivery_pin or "").strip()
            if not cleaned_pin:
                raise ValidationFailed(
                    "Введіть 4-значний PIN-код підтвердження отримання від клієнта."
                )
            if len(cleaned_pin) != 4 or not cleaned_pin.isdigit():
                raise ValidationFailed("PIN-код має складатися рівно з 4 цифр.")

            if cleaned_pin != order.delivery_pin:
                new_attempts = order.delivery_pin_attempts + 1
                Order.objects.filter(
                    pk=order.pk,
                    status=OrderStatus.IN_DELIVERY,
                ).update(delivery_pin_attempts=new_attempts)
                remaining_attempts = max(0, MAX_DELIVERY_PIN_ATTEMPTS - new_attempts)
                pin_mismatch = True
            else:
                return apply_transition(
                    order,
                    to_status=OrderStatus.DELIVERED,
                    actor=user,
                    actor_role=ActorRole.COURIER,
                    now=now,
                )
        else:
            return apply_transition(
                order,
                to_status=OrderStatus.DELIVERED,
                actor=user,
                actor_role=ActorRole.COURIER,
                now=now,
            )

    if pin_mismatch:
        if remaining_attempts == 0:
            raise ValidationFailed(
                f"Невірний PIN-код. Вичерпано всі {MAX_DELIVERY_PIN_ATTEMPTS} спроб — "
                "зверніться до адміністратора через підтримку."
            )
        raise ValidationFailed(
            f"Невірний PIN-код вручення. Залишилось спроб: {remaining_attempts} "
            f"із {MAX_DELIVERY_PIN_ATTEMPTS}."
        )
    raise AssertionError("Unreachable branch in complete_order_delivery().")


def admin_reset_delivery_pin_attempts(order_id: int, user: User) -> Order:
    """Reset failed PIN attempt counter on an in_delivery order (administrator action)."""
    _assert_admin_user(user)
    with transaction.atomic():
        order = _lock_order(order_id)
        if order.status != OrderStatus.IN_DELIVERY:
            raise InvalidTransition(
                "Скинути лічильник спроб PIN можна лише для замовлення у статусі «В дорозі»."
            )
        order.delivery_pin_attempts = 0
        order.save(update_fields=["delivery_pin_attempts", "updated_at"])
        return order


def admin_confirm_delivery_override(
    order_id: int,
    user: User,
    reason_text: str,
    *,
    cash_received: bool = False,
    now: datetime | None = None,
) -> OrderStatusTransition:
    """Admin override completing T13 delivery without PIN when client received order (C2).

    Preserves the exact 15-transition FSM & DB CHECK tuple for T13 while recording the
    administrator's email and mandatory justification in `OrderStatusTransition.reason_text`.
    """
    _assert_admin_user(user)
    cleaned_reason = (reason_text or "").strip()
    if not cleaned_reason:
        raise ValidationFailed("Вкажіть причину підтвердження доставки без PIN-коду.")

    with transaction.atomic():
        order = _lock_order(order_id)
        if order.status != OrderStatus.IN_DELIVERY or order.courier_id is None:
            raise InvalidTransition(
                "Підтвердити доставку без PIN можна лише для замовлення у статусі «В дорозі»."
            )
        if order.payment_method == PaymentMethod.CASH and cash_received is not True:
            raise ValidationFailed(
                "Для готівкового замовлення підтвердьте отримання готівки кур'єром."
            )
        courier_user = User.objects.get(pk=order.courier_id)
        audit_note = f"[Адмін-підтвердження без PIN ({user.email})]: {cleaned_reason}"[
            :MAX_REASON_TEXT_LENGTH
        ]
        return apply_transition(
            order,
            to_status=OrderStatus.DELIVERED,
            actor=courier_user,
            actor_role=ActorRole.COURIER,
            reason_text=audit_note,
            now=now,
        )


def fail_order_delivery(
    order_id: int,
    user: User,
    reason_code: str,
    reason_text: str = "",
    *,
    now: datetime | None = None,
) -> OrderStatusTransition:
    """T14 (COURIER_DELIVERY_FAILED): assigned courier marks delivery as failed.

    For cash orders acquires `ClientProfile FOR UPDATE` after `CourierProfile` and
    `Order` (strict global lock order `CourierProfile -> Order -> ClientProfile`) so
    opening a ClientDebt in Stage 6 serializes cleanly with concurrent client checkout.
    """
    with transaction.atomic():
        profile = _lock_courier_profile(user)
        order = _lock_order(order_id)
        _assert_courier_owns_order(order, profile)

        if (
            order.status == OrderStatus.IN_DELIVERY
            and order.payment_method == PaymentMethod.CASH
        ):
            ClientProfile.objects.get_or_create(user_id=order.client_id)
            ClientProfile.objects.select_for_update().get(pk=order.client_id)

        return apply_transition(
            order,
            to_status=OrderStatus.DELIVERY_FAILED,
            actor=user,
            actor_role=ActorRole.COURIER,
            reason_code=reason_code,
            reason_text=reason_text,
            now=now,
        )


def mark_order_ready(
    order_id: int,
    user: User,
    *,
    now: datetime | None = None,
) -> Order:
    """Set `ready_at` («Готове до видачі») without altering Order.status (03_FSM §2.1).

    - Allowed only for the venue owner while order is in `processing` or `courier_assigned`.
    - Idempotent if `ready_at` is already set in those statuses.
    - Does NOT change `status` and does NOT write to `OrderStatusTransition`.
    """
    venue = _assert_partner_user(user)
    current_time = now or timezone.now()

    with transaction.atomic():
        updated = Order.objects.filter(
            pk=order_id,
            venue_id=venue.pk,
            status__in=[OrderStatus.PROCESSING, OrderStatus.COURIER_ASSIGNED],
            ready_at__isnull=True,
        ).update(ready_at=current_time, updated_at=current_time)

        order = Order.objects.filter(pk=order_id).first()
        if order is None:
            raise OrderUnavailable("Замовлення не знайдено.")
        if order.venue_id != venue.pk:
            raise DomainError(
                "Недостатньо прав для роботи з чужим замовленням.",
                code="forbidden",
                http_status=403,
            )

        if updated == 1:
            return order

        # Idempotent success if already marked ready while still in processing/courier_assigned.
        if (
            order.status in {OrderStatus.PROCESSING, OrderStatus.COURIER_ASSIGNED}
            and order.ready_at is not None
        ):
            return order

        raise InvalidTransition(
            "Позначити замовлення готовим можна лише у статусах «В обробці» або «Кур'єр призначений»."
        )
