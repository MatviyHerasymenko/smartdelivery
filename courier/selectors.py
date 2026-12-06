"""Read selectors and lightweight polling payloads for the courier workspace.

Design invariants:
- No Order.status mutations happen here; lazy expiration delegates to
  `orders.services.expire_order_if_overdue`.
- Optional courier coordinates are used solely in-memory for Haversine distance
  to each venue and are NEVER persisted to the database.
- Cash-on-hand check delegates via `_get_courier_cash_on_hand` to
  `finance.selectors.get_courier_cash_on_hand`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from django.db.models import Count, Prefetch, Q, Sum
from django.db.models.functions import Coalesce
from django.urls import reverse
from django.utils import timezone

from accounts.models import CourierProfile
from core.exceptions import ValidationFailed
from core.geo import CoordInput, haversine_km, validate_coordinates
from core.models import PlatformSettings
from core.money import MONEY_ZERO
from core.timeutils import KYIV_TZ, to_kyiv
from orders import services as orders_services
from orders.constants import (
    ACTIVE_COURIER_STATUSES,
    FAILURE_REASON_CODES,
    OrderStatus,
    PaymentMethod,
    ReasonCode,
)
from orders.models import Order, OrderItem


@dataclass(frozen=True)
class QueueOrderItem:
    """One available order in the courier self-dispatch queue with computed flags."""

    order: Order
    distance_to_venue_km: Decimal | None
    is_cash_available: bool
    is_acceptable: bool
    unavailable_reason: str | None


def _get_courier_cash_on_hand(courier_profile: CourierProfile) -> Decimal:
    """Return courier's current cash on hand (delegates to finance.selectors via orders.services)."""
    return orders_services._get_courier_cash_on_hand(courier_profile)


def _format_kyiv(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return to_kyiv(dt).strftime("%d.%m.%Y %H:%M")


def _format_kyiv_time(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return to_kyiv(dt).strftime("%H:%M")


def _parse_optional_courier_coords(
    courier_lat: CoordInput | None,
    courier_lng: CoordInput | None,
) -> tuple[Decimal, Decimal] | None:
    """Validate optional courier coordinates pair without saving anything to DB."""
    if courier_lat is None and courier_lng is None:
        return None
    if courier_lat is None or courier_lng is None:
        raise ValidationFailed(
            "Необхідно передати обидві координати (широту та довготу)."
        )
    return validate_coordinates(courier_lat, courier_lng)


def expire_overdue_queue_orders(*, now: datetime | None = None) -> int:
    """Lazily expire overdue unassigned `processing` orders (T8) before reading the queue.

    Respects the requeue grace window (`last_courier_released_at + courier_requeue_grace_min`).
    """
    platform_settings = PlatformSettings.load()
    current_time = now or timezone.now()
    courier_deadline = current_time - timedelta(
        minutes=platform_settings.courier_search_timeout_min
    )
    requeue_deadline = current_time - timedelta(
        minutes=platform_settings.courier_requeue_grace_min
    )
    overdue_ids = list(
        Order.objects.filter(
            status=OrderStatus.PROCESSING,
            courier__isnull=True,
            confirmed_at__lte=courier_deadline,
        )
        .filter(
            Q(last_courier_released_at__isnull=True)
            | Q(last_courier_released_at__lte=requeue_deadline)
        )
        .values_list("id", flat=True)
    )
    expired_count = 0
    for oid in overdue_ids:
        log = orders_services.expire_order_if_overdue(
            oid,
            now=current_time,
            skip_locked=True,
        )
        if log is not None:
            expired_count += 1
    return expired_count


def get_available_queue(
    courier_profile: CourierProfile,
    courier_lat: CoordInput | None = None,
    courier_lng: CoordInput | None = None,
    *,
    now: datetime | None = None,
) -> list[QueueOrderItem]:
    """Return available unassigned orders (`processing`, `courier_id IS NULL`) for a courier.

    Steps:
    1. Defense-in-depth gate: unverified or inactive couriers never see the queue.
    2. Validate optional courier coordinates (in-memory only; never saved to DB).
    3. Trigger lazy T8 timeout check on overdue queue orders.
    4. Query `orders_order_queue_idx` with `confirmed_at > courier_deadline`.
    5. Compute optional Haversine distance to each venue and per-order availability
       flags (online status, active order presence, and cash-on-hand limit).
    """
    user = courier_profile.user
    if not user.is_active or not user.is_verified:
        return []

    validated_coords = _parse_optional_courier_coords(courier_lat, courier_lng)

    current_time = now or timezone.now()
    expire_overdue_queue_orders(now=current_time)

    platform_settings = PlatformSettings.load()
    courier_deadline = current_time - timedelta(
        minutes=platform_settings.courier_search_timeout_min
    )
    requeue_deadline = current_time - timedelta(
        minutes=platform_settings.courier_requeue_grace_min
    )
    not_expired_q = Q(confirmed_at__gt=courier_deadline)
    if platform_settings.courier_requeue_grace_min > 0:
        not_expired_q |= Q(last_courier_released_at__gt=requeue_deadline)

    cash_on_hand = _get_courier_cash_on_hand(courier_profile)
    cash_limit_reached = cash_on_hand >= platform_settings.courier_cash_limit
    has_active_order = Order.objects.filter(
        courier=courier_profile,
        status__in=ACTIVE_COURIER_STATUSES,
    ).exists()

    # Uses PostgreSQL partial index `orders_order_queue_idx` (status='processing', courier_id IS NULL).
    orders = list(
        Order.objects.filter(
            status=OrderStatus.PROCESSING,
            courier__isnull=True,
        )
        .filter(not_expired_q)
        .select_related("venue", "venue__category")
        .annotate(
            items_lines_count=Count("items", distinct=True),
            items_units_count=Coalesce(Sum("items__quantity"), 0),
        )
        .only(
            "id",
            "status",
            "payment_method",
            "payment_status",
            "distance_km",
            "items_total",
            "delivery_fee",
            "total",
            "delivery_address_text",
            "delivery_floor",
            "delivery_lat",
            "delivery_lng",
            "cash_change_from",
            "estimated_prep_minutes",
            "last_courier_released_at",
            "confirmed_at",
            "ready_at",
            "created_at",
            "venue__id",
            "venue__name",
            "venue__address_text",
            "venue__latitude",
            "venue__longitude",
            "venue__phone",
            "venue__category__name",
        )
        .order_by("confirmed_at", "id")
    )

    items: list[QueueOrderItem] = []
    for order in orders:
        distance_to_venue: Decimal | None = None
        if validated_coords is not None:
            distance_to_venue = haversine_km(
                validated_coords[0],
                validated_coords[1],
                order.venue.latitude,
                order.venue.longitude,
            )

        is_cash_order = order.payment_method == PaymentMethod.CASH
        is_cash_available = (not is_cash_order) or (not cash_limit_reached)

        if has_active_order:
            is_acceptable = False
            unavailable_reason: str | None = "У вас уже є активне замовлення."
        elif not courier_profile.is_online:
            is_acceptable = False
            unavailable_reason = "Перейдіть у статус «Онлайн», щоб приймати замовлення."
        elif not is_cash_available:
            is_acceptable = False
            unavailable_reason = (
                "Досягнуто ліміт готівки на руках. Готівкові замовлення тимчасово недоступні."
            )
        else:
            is_acceptable = True
            unavailable_reason = None

        items.append(
            QueueOrderItem(
                order=order,
                distance_to_venue_km=distance_to_venue,
                is_cash_available=is_cash_available,
                is_acceptable=is_acceptable,
                unavailable_reason=unavailable_reason,
            )
        )

    if validated_coords is not None:
        items.sort(
            key=lambda item: (
                item.distance_to_venue_km
                if item.distance_to_venue_km is not None
                else Decimal("999999.99"),
                item.order.confirmed_at or item.order.created_at,
                item.order.pk,
            )
        )

    return items


def get_active_order(courier_profile: CourierProfile) -> Order | None:
    """Return the courier's single active order (`courier_assigned` or `in_delivery`), if any."""
    items_qs = OrderItem.objects.prefetch_related("modifiers").order_by("id")
    return (
        Order.objects.filter(
            courier=courier_profile,
            status__in=ACTIVE_COURIER_STATUSES,
        )
        .select_related("venue", "venue__category", "client")
        .prefetch_related(Prefetch("items", queryset=items_qs))
        .first()
    )


def _normalize_period_bound(value: datetime | date | None) -> datetime | None:
    """Convert date or naive datetime into a timezone-aware Europe/Kyiv datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if timezone.is_naive(value):
            return value.replace(tzinfo=KYIV_TZ)
        return value
    return datetime.combine(value, time.min, tzinfo=KYIV_TZ)


def get_courier_delivery_stats(
    courier_profile: CourierProfile,
    date_from: datetime | date | None = None,
    date_to: datetime | date | None = None,
) -> dict[str, Any]:
    """Aggregate completed delivery statistics for a courier over half-open period [date_from, date_to).

    Counts delivered and delivery_failed orders separately (per 03_FSM_AND_FINANCE.md §7.3),
    sums courier delivery earnings (`delivery_fee`), and sums cash collected on delivered
    cash orders.
    """
    qs = Order.objects.filter(
        courier=courier_profile,
        status__in=[OrderStatus.DELIVERED, OrderStatus.DELIVERY_FAILED],
    )

    start_dt = _normalize_period_bound(date_from)
    end_dt = _normalize_period_bound(date_to)
    if start_dt is not None:
        qs = qs.filter(closed_at__gte=start_dt)
    if end_dt is not None:
        qs = qs.filter(closed_at__lt=end_dt)

    agg = qs.aggregate(
        delivered_count=Count("id", filter=Q(status=OrderStatus.DELIVERED)),
        failed_count=Count("id", filter=Q(status=OrderStatus.DELIVERY_FAILED)),
        earnings_total=Coalesce(Sum("delivery_fee"), MONEY_ZERO),
        cash_collected_total=Coalesce(
            Sum(
                "total",
                filter=Q(
                    status=OrderStatus.DELIVERED,
                    payment_method=PaymentMethod.CASH,
                ),
            ),
            MONEY_ZERO,
        ),
    )

    delivered_count = int(agg["delivered_count"] or 0)
    failed_count = int(agg["failed_count"] or 0)
    return {
        "delivered_count": delivered_count,
        "failed_count": failed_count,
        "total_completed": delivered_count + failed_count,
        "earnings_total": agg["earnings_total"],
        "cash_collected_total": agg["cash_collected_total"],
    }


def serialize_queue_item(
    item: QueueOrderItem,
    *,
    platform_settings: PlatformSettings | None = None,
    courier_search_timeout_min: int | None = None,
) -> dict[str, Any]:
    order = item.order
    settings_obj = platform_settings if platform_settings is not None else PlatformSettings.load()
    deadline_dt = orders_services.get_courier_search_deadline(order, settings_obj)
    deadline_time = _format_kyiv_time(deadline_dt) if deadline_dt is not None else None
    deadline_iso = deadline_dt.isoformat() if deadline_dt is not None else None

    estimated_ready_at = None
    if (
        order.confirmed_at is not None
        and order.estimated_prep_minutes is not None
        and order.ready_at is None
    ):
        estimated_ready_at = _format_kyiv_time(
            order.confirmed_at + timedelta(minutes=order.estimated_prep_minutes)
        )

    lines_count = int(getattr(order, "items_lines_count", 0) or 0)
    units_count = int(getattr(order, "items_units_count", 0) or 0)

    return {
        "id": order.pk,
        "venue": {
            "id": order.venue_id,
            "name": order.venue.name,
            "category": order.venue.category.name,
            "address_text": order.venue.address_text,
            "lat": float(order.venue.latitude),
            "lng": float(order.venue.longitude),
        },
        # Privacy before T6: expose floor (helps foot/bike courier) but NOT apartment or intercom!
        "delivery": {
            "address_text": order.delivery_address_text,
            "floor": order.delivery_floor,
            "lat": float(order.delivery_lat),
            "lng": float(order.delivery_lng),
        },
        "distance_km": f"{order.distance_km:.2f}",
        "distance_to_venue_km": (
            f"{item.distance_to_venue_km:.2f}"
            if item.distance_to_venue_km is not None
            else None
        ),
        "delivery_fee": f"{order.delivery_fee:.2f}",
        "items_total": f"{order.items_total:.2f}",
        "total": f"{order.total:.2f}",
        "items_lines_count": lines_count,
        "items_units_count": units_count,
        "payment_method": order.payment_method,
        "payment_method_display": order.get_payment_method_display(),
        "cash_change_from": (
            f"{order.cash_change_from:.2f}" if order.cash_change_from is not None else None
        ),
        "is_ready": order.ready_at is not None,
        "ready_label": "Готове до видачі" if order.ready_at is not None else "Готується",
        "estimated_prep_minutes": order.estimated_prep_minutes,
        "estimated_ready_at": estimated_ready_at,
        "confirmed_at": _format_kyiv(order.confirmed_at),
        "search_deadline_time": deadline_time,
        "search_deadline_iso": deadline_iso,
        "is_cash_available": item.is_cash_available,
        "is_acceptable": item.is_acceptable,
        "unavailable_reason": item.unavailable_reason,
        "accept_url": reverse("courier:accept_order", kwargs={"order_id": order.pk}),
    }


def get_queue_poll_payload(
    courier_profile: CourierProfile,
    courier_lat: CoordInput | None = None,
    courier_lng: CoordInput | None = None,
) -> dict[str, Any]:
    """Build lightweight JSON payload for `/courier/queue/poll/`."""
    platform_settings = PlatformSettings.load()
    queue_items = get_available_queue(
        courier_profile,
        courier_lat=courier_lat,
        courier_lng=courier_lng,
    )
    active_order_id = (
        Order.objects.filter(
            courier=courier_profile,
            status__in=ACTIVE_COURIER_STATUSES,
        )
        .values_list("id", flat=True)
        .first()
    )
    cash_on_hand = _get_courier_cash_on_hand(courier_profile)
    cash_limit = platform_settings.courier_cash_limit
    cash_limit_reached = cash_on_hand >= cash_limit

    now_dt = timezone.now()
    return {
        "is_online": courier_profile.is_online,
        "has_active_order": active_order_id is not None,
        "active_order_id": active_order_id,
        "active_order_url": reverse("courier:active_order"),
        "cash_on_hand": f"{cash_on_hand:.2f}",
        "courier_cash_limit": f"{cash_limit:.2f}",
        "cash_limit_reached": cash_limit_reached,
        "polled_at": _format_kyiv(now_dt),
        "server_now": now_dt.isoformat(),
        "count": len(queue_items),
        "orders": [
            serialize_queue_item(
                item,
                platform_settings=platform_settings,
            )
            for item in queue_items
        ],
    }


_ORDER_UNSET = object()


def get_failure_reason_choices() -> list[tuple[str, str]]:
    """Return ordered (code, Ukrainian label) pairs for T14 delivery failure modal."""
    ordered = (
        ReasonCode.CLIENT_UNREACHABLE,
        ReasonCode.CLIENT_REFUSED,
        ReasonCode.WRONG_ADDRESS,
        ReasonCode.OTHER,
    )
    return [(code.value, code.label) for code in ordered if code in FAILURE_REASON_CODES]


def get_active_order_poll_payload(
    courier_profile: CourierProfile,
    *,
    order: Any = _ORDER_UNSET,
) -> dict[str, Any]:
    """Build lightweight JSON payload for `/courier/active/poll/`."""
    active_order = get_active_order(courier_profile) if order is _ORDER_UNSET else order
    polled_at = _format_kyiv(timezone.now())
    if active_order is None:
        return {
            "is_online": courier_profile.is_online,
            "has_active_order": False,
            "polled_at": polled_at,
            "queue_url": reverse("courier:queue"),
            "order": None,
        }

    order = active_order
    platform_settings = PlatformSettings.load()
    now_dt = timezone.now()
    sla_info = orders_services.get_order_sla_info(order, platform_settings, now=now_dt)

    is_assigned = order.status == OrderStatus.COURIER_ASSIGNED
    is_in_delivery = order.status == OrderStatus.IN_DELIVERY
    is_ready = order.ready_at is not None
    pin_attempts_remaining = max(
        0,
        orders_services.MAX_DELIVERY_PIN_ATTEMPTS - order.delivery_pin_attempts,
    )

    estimated_ready_at = None
    if (
        order.confirmed_at is not None
        and order.estimated_prep_minutes is not None
        and not is_ready
        and is_assigned
    ):
        estimated_ready_at = _format_kyiv_time(
            order.confirmed_at + timedelta(minutes=order.estimated_prep_minutes)
        )

    # IMPORTANT: `delivery_pin` is NEVER exposed to couriers!
    return {
        "is_online": courier_profile.is_online,
        "has_active_order": True,
        "polled_at": polled_at,
        "server_now": now_dt.isoformat(),
        "queue_url": reverse("courier:queue"),
        "order": {
            "id": order.pk,
            "pickup_code": order.pickup_code,
            "status": order.status,
            "status_display": order.get_status_display(),
            "is_ready": is_ready,
            "ready_label": (
                ("Готове до видачі" if is_ready else "Готується")
                if is_assigned
                else None
            ),
            "estimated_prep_minutes": order.estimated_prep_minutes,
            "estimated_ready_at": estimated_ready_at,
            "ready_at": _format_kyiv(order.ready_at),
            "confirmed_at": _format_kyiv(order.confirmed_at),
            "courier_assigned_at": _format_kyiv(order.courier_assigned_at),
            "picked_up_at": _format_kyiv(order.picked_up_at),
            "picked_up_iso": order.picked_up_at.isoformat() if order.picked_up_at else None,
            "payment_method": order.payment_method,
            "payment_method_display": order.get_payment_method_display(),
            "payment_status": order.payment_status,
            "payment_status_display": order.get_payment_status_display(),
            "cash_change_from": (
                f"{order.cash_change_from:.2f}" if order.cash_change_from is not None else None
            ),
            "requires_cash_confirmation": (
                is_in_delivery and order.payment_method == PaymentMethod.CASH
            ),
            "requires_pin_confirmation": (
                is_in_delivery and platform_settings.require_delivery_pin
            ),
            "pin_attempts_remaining": pin_attempts_remaining,
            "pin_locked": pin_attempts_remaining == 0,
            "sla": sla_info,
            "distance_km": f"{order.distance_km:.2f}",
            "items_total": f"{order.items_total:.2f}",
            "delivery_fee": f"{order.delivery_fee:.2f}",
            "total": f"{order.total:.2f}",
            "customer_comment": order.customer_comment,
            "courier_comment": order.courier_comment,
            "venue": {
                "name": order.venue.name,
                "address_text": order.venue.address_text,
                "phone": order.venue.phone,
                "lat": float(order.venue.latitude),
                "lng": float(order.venue.longitude),
            },
            "client": {
                "full_name": order.client.full_name,
                "contact_phone": order.contact_phone,
                "delivery_address_text": order.delivery_address_text,
                "delivery_details": order.formatted_delivery_details,
                "lat": float(order.delivery_lat),
                "lng": float(order.delivery_lng),
            },
            "can_refuse": is_assigned,
            "can_pickup": is_assigned and is_ready,
            "can_deliver": is_in_delivery,
            "can_fail": is_in_delivery,
            "items": [
                {
                    "item_name": item.item_name,
                    "quantity": item.quantity,
                    "line_total": f"{item.line_total:.2f}",
                    "modifiers": [
                        {
                            "group_name": mod.group_name,
                            "modifier_name": mod.modifier_name,
                        }
                        for mod in item.modifiers.all()
                    ],
                }
                for item in order.items.all()
            ],
            "urls": {
                "refuse": reverse("courier:refuse_order", kwargs={"order_id": order.pk}),
                "pickup": reverse("courier:pickup_order", kwargs={"order_id": order.pk}),
                "deliver": reverse("courier:deliver_order", kwargs={"order_id": order.pk}),
                "fail": reverse("courier:fail_delivery", kwargs={"order_id": order.pk}),
            },
        },
    }
