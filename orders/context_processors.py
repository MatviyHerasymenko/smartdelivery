"""Template context processors for navigation badges and active order banner (Б2, Г1, Г8)."""

from __future__ import annotations

from typing import Any

from django.db import DatabaseError
from django.db.models import Sum
from django.http import HttpRequest

from accounts.models import UserRole
from core.models import SupportTicket, TicketStatus
from orders.constants import FINAL_STATUSES, OrderStatus
from orders.guest_cart import get_guest_cart_items_count
from orders.models import CartItem, Order


def cart_badge(request: HttpRequest) -> dict[str, Any]:
    """Expose role-aware nav counters, guest/client cart badge, and client active-order banner."""
    ctx: dict[str, Any] = {
        "nav_cart_items_count": 0,
        "nav_active_client_order": None,
        "nav_partner_incoming_count": 0,
        "nav_courier_active_order_id": None,
        "nav_open_tickets_count": 0,
    }
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        session = getattr(request, "session", None)
        if session is not None:
            ctx["nav_cart_items_count"] = get_guest_cart_items_count(session)
        return ctx

    role = getattr(user, "role", None)
    try:
        if not getattr(user, "is_staff", False):
            ctx["nav_open_tickets_count"] = SupportTicket.objects.filter(
                author=user,
                ticket_status__in=(TicketStatus.OPEN, TicketStatus.IN_PROGRESS),
            ).count()

        if role == UserRole.CLIENT:
            total_qty = (
                CartItem.objects.filter(cart__client=user).aggregate(total=Sum("quantity"))[
                    "total"
                ]
                or 0
            )
            ctx["nav_cart_items_count"] = int(total_qty)
            ctx["nav_active_client_order"] = (
                Order.objects.filter(client=user)
                .exclude(status__in=FINAL_STATUSES)
                .select_related("venue")
                .order_by("-created_at", "-id")
                .first()
            )
        elif role == UserRole.PARTNER and getattr(user, "is_verified", False):
            ctx["nav_partner_incoming_count"] = Order.objects.filter(
                venue__owner=user,
                status=OrderStatus.PENDING_PARTNER,
            ).count()
        elif role == UserRole.COURIER and getattr(user, "is_verified", False):
            active_order = (
                Order.objects.filter(
                    courier__user=user,
                    status__in=(OrderStatus.COURIER_ASSIGNED, OrderStatus.IN_DELIVERY),
                )
                .only("id")
                .first()
            )
            if active_order is not None:
                ctx["nav_courier_active_order_id"] = active_order.pk
    except DatabaseError:
        return ctx

    return ctx
