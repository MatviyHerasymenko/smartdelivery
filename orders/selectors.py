"""Lightweight read selectors for order status polling and partner dashboard."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from django.core.exceptions import PermissionDenied
from django.db.models import Prefetch
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from catalog.models import Venue
from core.models import PlatformSettings
from core.timeutils import to_kyiv
from orders.constants import FINAL_STATUSES, OrderStatus
from orders.models import Order, OrderItem
from orders.review_selectors import get_courier_rating_summary
from orders.services import (
    expire_order_if_overdue,
    get_courier_search_deadline,
    get_order_sla_info,
    process_all_overdue_orders,
)

PARTNER_HISTORY_LIMIT = 20

ACTIVE_PARTNER_STATUSES: tuple[str, ...] = (
    OrderStatus.PROCESSING,
    OrderStatus.COURIER_ASSIGNED,
    OrderStatus.IN_DELIVERY,
)

READY_DISPLAY_STATUSES: frozenset[str] = frozenset(
    {
        OrderStatus.PROCESSING,
        OrderStatus.COURIER_ASSIGNED,
    }
)

TIMEOUT_ELIGIBLE_STATUSES: frozenset[str] = frozenset(
    {
        OrderStatus.PENDING_PARTNER,
        OrderStatus.PROCESSING,
    }
)


def _format_kyiv(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return to_kyiv(dt).strftime("%d.%m.%Y %H:%M")


def _format_kyiv_time(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return to_kyiv(dt).strftime("%H:%M")


def _ready_label_for_order(status: str, ready_at: datetime | None) -> str | None:
    if status not in READY_DISPLAY_STATUSES:
        return None
    return "Готове до видачі" if ready_at is not None else "Готується"


def _fetch_client_status_order(order_id: int) -> Order | None:
    return (
        Order.objects.select_related("courier__user", "venue")
        .only(
            "id",
            "checkout_token",
            "client_id",
            "status",
            "payment_method",
            "payment_status",
            "delivery_pin",
            "estimated_prep_minutes",
            "last_courier_released_at",
            "created_at",
            "confirmed_at",
            "ready_at",
            "courier_assigned_at",
            "picked_up_at",
            "closed_at",
            "outcome_reason_code",
            "outcome_reason_text",
            "updated_at",
            "courier_id",
            "courier__transport_type",
            "courier__user__full_name",
            "courier__user__phone",
            "venue__phone",
        )
        .filter(pk=order_id)
        .first()
    )


def _short_person_name(full_name: str) -> str:
    """Display courier name cleanly as 'FirstName L.' when full name has multiple parts."""
    parts = (full_name or "").strip().split()
    if len(parts) >= 2:
        return f"{parts[0]} {parts[1][0]}."
    return (full_name or "").strip()


def get_client_order_status_payload(
    order_id: int,
    client: User,
) -> dict[str, Any] | None:
    """Return lightweight status payload for client polling (`/orders/<id>/status/`).

    - Verifies ownership BEFORE triggering lazy timeout check (`expire_order_if_overdue`).
    - Masks personal courier phone once the order reaches any final status (C3).
    - Exposes 4-digit `delivery_pin` ONLY to the order's client while `in_delivery` (C2).
    - Includes server clock (`server_now`) and exact UTC deadlines for drift-free JS timers.
    """
    order = _fetch_client_status_order(order_id)
    if order is None:
        return None
    if order.client_id != client.pk:
        raise PermissionDenied("Недостатньо прав для перегляду чужого замовлення.")

    if order.status in TIMEOUT_ELIGIBLE_STATUSES:
        if expire_order_if_overdue(order_id) is not None:
            order = _fetch_client_status_order(order_id)
            if order is None:
                return None

    platform_settings = PlatformSettings.load()
    now_dt = timezone.now()
    is_final = order.status in FINAL_STATUSES
    is_active_delivery = order.status in {OrderStatus.COURIER_ASSIGNED, OrderStatus.IN_DELIVERY}

    courier_payload = None
    if order.courier_id is not None:
        courier_rating = get_courier_rating_summary(order.courier)
        courier_payload = {
            "full_name": (
                order.courier.user.full_name
                if is_active_delivery
                else _short_person_name(order.courier.user.full_name)
            ),
            # Contextual contact masking (C3): hide courier's personal phone once order is final.
            "phone": order.courier.user.phone if is_active_delivery else None,
            "phone_masked": not is_active_delivery,
            "transport_type": order.courier.transport_type,
            "transport_type_display": order.courier.get_transport_type_display(),
            "rating_avg": f"{courier_rating.average:.1f}" if courier_rating.has_ratings else None,
            "reviews_count": courier_rating.count,
        }

    confirm_deadline_iso = None
    if order.status == OrderStatus.PENDING_PARTNER:
        confirm_deadline_iso = (
            order.created_at + timedelta(minutes=platform_settings.partner_confirm_timeout_min)
        ).isoformat()

    search_deadline_iso = None
    if order.status == OrderStatus.PROCESSING and order.confirmed_at is not None:
        search_dl = get_courier_search_deadline(order, platform_settings)
        if search_dl is not None:
            search_deadline_iso = search_dl.isoformat()

    estimated_ready_at = None
    estimated_ready_iso = None
    if (
        order.confirmed_at is not None
        and order.estimated_prep_minutes is not None
        and order.ready_at is None
        and order.status in READY_DISPLAY_STATUSES
    ):
        est_dt = order.confirmed_at + timedelta(minutes=order.estimated_prep_minutes)
        estimated_ready_at = _format_kyiv_time(est_dt)
        estimated_ready_iso = est_dt.isoformat()

    sla_info = get_order_sla_info(order, platform_settings, now=now_dt)

    # Show delivery PIN only to the owning client while the order is actively in_delivery (C2).
    delivery_pin = (
        order.delivery_pin
        if (order.status == OrderStatus.IN_DELIVERY and platform_settings.require_delivery_pin)
        else None
    )

    return {
        "order_id": order.pk,
        "status": order.status,
        "status_display": order.get_status_display(),
        "is_final": is_final,
        "can_cancel": order.status == OrderStatus.PENDING_PARTNER,
        "is_ready": order.ready_at is not None,
        "ready_label": _ready_label_for_order(order.status, order.ready_at),
        "payment_method": order.payment_method,
        "payment_method_display": order.get_payment_method_display(),
        "payment_status": order.payment_status,
        "payment_status_display": order.get_payment_status_display(),
        "venue_phone": order.venue.phone if not is_final else None,
        "courier": courier_payload,
        "delivery_pin": delivery_pin,
        "estimated_prep_minutes": order.estimated_prep_minutes,
        "estimated_ready_at": estimated_ready_at,
        "estimated_ready_iso": estimated_ready_iso,
        "confirm_deadline_iso": confirm_deadline_iso,
        "search_deadline_iso": search_deadline_iso,
        "server_now": now_dt.isoformat(),
        "sla": sla_info,
        "outcome_reason_code": order.outcome_reason_code,
        "outcome_reason_display": (
            order.get_outcome_reason_code_display()
            if order.outcome_reason_code
            else None
        ),
        "outcome_reason_text": order.outcome_reason_text,
        "timestamps": {
            "created_at": _format_kyiv(order.created_at),
            "confirmed_at": _format_kyiv(order.confirmed_at),
            "ready_at": _format_kyiv(order.ready_at),
            "courier_assigned_at": _format_kyiv(order.courier_assigned_at),
            "picked_up_at": _format_kyiv(order.picked_up_at),
            "closed_at": _format_kyiv(order.closed_at),
        },
        "updated_at": order.updated_at.isoformat(),
    }


def get_partner_orders_for_dashboard(
    venue: Venue,
    *,
    history_limit: int = PARTNER_HISTORY_LIMIT,
) -> dict[str, list[Order]]:
    """Fetch incoming, active, and recent history orders for the partner dashboard.

    Runs lazy timeout expiration for this venue first so stale orders are settled
    immediately on page load.
    """
    process_all_overdue_orders(venue_id=venue.pk)

    items_qs = OrderItem.objects.prefetch_related("modifiers").order_by("id")
    base_qs = (
        Order.objects.filter(venue=venue)
        .select_related("client", "courier__user")
        .prefetch_related(Prefetch("items", queryset=items_qs))
    )

    incoming = list(
        base_qs.filter(status=OrderStatus.PENDING_PARTNER).order_by("created_at", "id")
    )
    active = list(
        base_qs.filter(status__in=ACTIVE_PARTNER_STATUSES).order_by(
            "confirmed_at", "id"
        )
    )
    history = list(
        Order.objects.filter(venue=venue, status__in=FINAL_STATUSES)
        .only(
            "id",
            "status",
            "payment_method",
            "payment_status",
            "total",
            "closed_at",
            "outcome_reason_code",
            "outcome_reason_text",
        )
        .order_by("-closed_at", "-id")[:history_limit]
    )
    return {
        "incoming": incoming,
        "active": active,
        "history": history,
    }


def _serialize_partner_order(
    order: Order,
    *,
    platform_settings: PlatformSettings,
    now_dt: datetime,
    include_items: bool = True,
) -> dict[str, Any]:
    """Serialize a partner order into a compact JSON representation for polling.

    Masks client & courier personal phone numbers once the order reaches FINAL_STATUSES (C3),
    and NEVER includes `delivery_pin` (visible strictly to client & admin).
    """
    is_final = order.status in FINAL_STATUSES
    is_active_courier = order.status in {OrderStatus.COURIER_ASSIGNED, OrderStatus.IN_DELIVERY}

    courier_info = None
    if order.courier_id is not None:
        courier_info = {
            "full_name": order.courier.user.full_name,
            "phone": order.courier.user.phone if is_active_courier else "",
            "transport_type_display": order.courier.get_transport_type_display(),
        }

    items_data: list[dict[str, Any]] = []
    if include_items:
        for item in order.items.all():
            items_data.append(
                {
                    "item_name": item.item_name,
                    "quantity": item.quantity,
                    "unit_price": f"{item.unit_price:.2f}",
                    "line_total": f"{item.line_total:.2f}",
                    "modifiers": [
                        {
                            "group_name": mod.group_name,
                            "modifier_name": mod.modifier_name,
                            "price_delta": f"{mod.price_delta:.2f}",
                        }
                        for mod in item.modifiers.all()
                    ],
                }
            )

    confirm_deadline = None
    confirm_deadline_iso = None
    if order.status == OrderStatus.PENDING_PARTNER:
        dl = order.created_at + timedelta(minutes=platform_settings.partner_confirm_timeout_min)
        confirm_deadline = _format_kyiv_time(dl)
        confirm_deadline_iso = dl.isoformat()

    search_deadline_iso = None
    if order.status == OrderStatus.PROCESSING and order.confirmed_at is not None:
        sdl = get_courier_search_deadline(order, platform_settings)
        if sdl is not None:
            search_deadline_iso = sdl.isoformat()

    estimated_ready_at = None
    if (
        order.confirmed_at is not None
        and order.estimated_prep_minutes is not None
        and order.ready_at is None
        and order.status in READY_DISPLAY_STATUSES
    ):
        estimated_ready_at = _format_kyiv_time(
            order.confirmed_at + timedelta(minutes=order.estimated_prep_minutes)
        )

    can_mark_ready = (
        order.status in READY_DISPLAY_STATUSES and order.ready_at is None
    )
    can_cancel_before_pickup = order.status in READY_DISPLAY_STATUSES
    sla_info = get_order_sla_info(order, platform_settings, now=now_dt)

    return {
        "id": order.pk,
        "pickup_code": order.pickup_code,
        "status": order.status,
        "status_display": order.get_status_display(),
        "is_ready": order.ready_at is not None,
        "ready_label": _ready_label_for_order(order.status, order.ready_at),
        "payment_method": order.payment_method,
        "payment_method_display": order.get_payment_method_display(),
        "payment_status": order.payment_status,
        "payment_status_display": order.get_payment_status_display(),
        "items_total": f"{order.items_total:.2f}",
        "delivery_fee": f"{order.delivery_fee:.2f}",
        "total": f"{order.total:.2f}",
        "client_name": order.client.full_name,
        "contact_phone": "" if is_final else order.contact_phone,
        "delivery_address_text": "" if is_final else order.delivery_address_text,
        "customer_comment": order.customer_comment,
        "estimated_prep_minutes": order.estimated_prep_minutes,
        "estimated_ready_at": estimated_ready_at,
        "courier": courier_info,
        "created_at": _format_kyiv(order.created_at),
        "confirmed_at": _format_kyiv(order.confirmed_at),
        "ready_at": _format_kyiv(order.ready_at),
        "closed_at": _format_kyiv(order.closed_at),
        "confirm_deadline_time": confirm_deadline,
        "confirm_deadline_iso": confirm_deadline_iso,
        "search_deadline_iso": search_deadline_iso,
        "sla": sla_info,
        "outcome_reason_code": order.outcome_reason_code,
        "outcome_reason_display": (
            order.get_outcome_reason_code_display()
            if order.outcome_reason_code
            else None
        ),
        "outcome_reason_text": order.outcome_reason_text,
        "can_confirm": order.status == OrderStatus.PENDING_PARTNER,
        "can_reject": order.status == OrderStatus.PENDING_PARTNER,
        "can_mark_ready": can_mark_ready,
        "can_cancel": can_cancel_before_pickup,
        "items": items_data,
        "urls": {
            "confirm": reverse(
                "orders:partner_order_confirm", kwargs={"order_id": order.pk}
            ),
            "reject": reverse(
                "orders:partner_order_reject", kwargs={"order_id": order.pk}
            ),
            "ready": reverse(
                "orders:partner_order_ready", kwargs={"order_id": order.pk}
            ),
            "cancel": reverse(
                "orders:partner_order_cancel", kwargs={"order_id": order.pk}
            ),
            "support": f"{reverse('core:support_list')}?order_id={order.pk}",
        },
    }


def get_partner_orders_poll_payload(
    venue: Venue,
    *,
    history_limit: int = PARTNER_HISTORY_LIMIT,
) -> dict[str, Any]:
    """Return lightweight JSON payload for partner dashboard polling (`/partner/orders/poll/`).

    Triggers lazy timeout expiration for this venue and selects only the columns
    needed to keep incoming, active, and recent history sections synchronized.
    """
    process_all_overdue_orders(venue_id=venue.pk)
    platform_settings = PlatformSettings.load()

    items_qs = (
        OrderItem.objects.only(
            "id",
            "order_id",
            "item_name",
            "base_price",
            "modifiers_price",
            "quantity",
            "unit_price",
            "line_total",
        )
        .prefetch_related("modifiers")
        .order_by("id")
    )
    active_and_incoming_fields = (
        "id",
        "checkout_token",
        "venue_id",
        "client_id",
        "courier_id",
        "status",
        "payment_method",
        "payment_status",
        "items_total",
        "delivery_fee",
        "total",
        "contact_phone",
        "delivery_address_text",
        "customer_comment",
        "estimated_prep_minutes",
        "last_courier_released_at",
        "created_at",
        "confirmed_at",
        "ready_at",
        "courier_assigned_at",
        "picked_up_at",
        "closed_at",
        "outcome_reason_code",
        "outcome_reason_text",
        "client__full_name",
        "courier__transport_type",
        "courier__user__full_name",
        "courier__user__phone",
    )

    incoming_orders = list(
        Order.objects.filter(venue=venue, status=OrderStatus.PENDING_PARTNER)
        .select_related("client", "courier__user")
        .only(*active_and_incoming_fields)
        .prefetch_related(Prefetch("items", queryset=items_qs))
        .order_by("created_at", "id")
    )
    active_orders = list(
        Order.objects.filter(venue=venue, status__in=ACTIVE_PARTNER_STATUSES)
        .select_related("client", "courier__user")
        .only(*active_and_incoming_fields)
        .prefetch_related(Prefetch("items", queryset=items_qs))
        .order_by("confirmed_at", "id")
    )
    history_orders = list(
        Order.objects.filter(venue=venue, status__in=FINAL_STATUSES)
        .select_related("client", "courier__user")
        .only(*active_and_incoming_fields)
        .order_by("-closed_at", "-id")[:history_limit]
    )

    now_dt = timezone.now()
    return {
        "venue_id": venue.pk,
        "venue_default_prep_minutes": venue.default_prep_minutes,
        "polled_at": _format_kyiv(now_dt),
        "server_now": now_dt.isoformat(),
        "counts": {
            "incoming": len(incoming_orders),
            "active": len(active_orders),
            "history": len(history_orders),
        },
        "incoming": [
            _serialize_partner_order(
                o, platform_settings=platform_settings, now_dt=now_dt, include_items=True
            )
            for o in incoming_orders
        ],
        "active": [
            _serialize_partner_order(
                o, platform_settings=platform_settings, now_dt=now_dt, include_items=True
            )
            for o in active_orders
        ],
        "history": [
            _serialize_partner_order(
                o, platform_settings=platform_settings, now_dt=now_dt, include_items=False
            )
            for o in history_orders
        ],
    }
