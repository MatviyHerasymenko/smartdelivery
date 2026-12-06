"""Template tags providing live operational pulse counters for Django Admin home (G6, D2)."""

from __future__ import annotations

from decimal import Decimal

from django import template
from django.utils import timezone

from accounts.models import CourierProfile, User, UserRole
from core.models import PlatformSettings, SupportTicket, TicketCategory, TicketStatus
from finance.models import ClientDebt, DebtStatus, FinanceRequest, FinanceRequestStatus
from finance.selectors import get_courier_cash_on_hand
from orders.models import Order
from orders.services import get_sla_overdue_orders_q

register = template.Library()


@register.simple_tag
def get_admin_operations_pulse() -> dict:
    """Compute real-time platform operational alerts for the Admin index page."""
    settings_obj = PlatformSettings.load()
    now_dt = timezone.now()

    unverified_partners = User.objects.filter(
        role=UserRole.PARTNER, is_verified=False, is_active=True
    ).count()
    unverified_couriers = User.objects.filter(
        role=UserRole.COURIER, is_verified=False, is_active=True
    ).count()

    open_tickets = SupportTicket.objects.filter(
        ticket_status__in=[TicketStatus.OPEN, TicketStatus.IN_PROGRESS]
    ).count()
    urgent_tickets = SupportTicket.objects.filter(
        category=TicketCategory.COURIER_EMERGENCY,
        ticket_status__in=[TicketStatus.OPEN, TicketStatus.IN_PROGRESS],
    ).count()

    pending_finance_requests = FinanceRequest.objects.filter(
        request_status=FinanceRequestStatus.PENDING
    ).count()

    open_debts = ClientDebt.objects.filter(status=DebtStatus.OPEN).count()

    # Overdue / SLA-breached active orders matching get_order_sla_info() and OrderSlaFilter.
    stuck_orders = Order.objects.filter(
        get_sla_overdue_orders_q(settings_obj, now=now_dt)
    ).count()

    # Couriers at or above 80% of cash limit.
    cash_warning_threshold = (
        settings_obj.courier_cash_limit * Decimal("0.80")
        if settings_obj.courier_cash_limit > Decimal("0.00")
        else Decimal("0.00")
    )
    couriers_near_cash_limit = 0
    if cash_warning_threshold > Decimal("0.00"):
        for profile in CourierProfile.objects.filter(
            user__is_active=True, user__is_verified=True
        ):
            if get_courier_cash_on_hand(profile) >= cash_warning_threshold:
                couriers_near_cash_limit += 1

    return {
        "unverified_total": unverified_partners + unverified_couriers,
        "unverified_partners": unverified_partners,
        "unverified_couriers": unverified_couriers,
        "open_tickets": open_tickets,
        "urgent_tickets": urgent_tickets,
        "pending_finance_requests": pending_finance_requests,
        "stuck_orders": stuck_orders,
        "open_debts": open_debts,
        "couriers_near_cash_limit": couriers_near_cash_limit,
        "settings_id": settings_obj.pk,
    }
