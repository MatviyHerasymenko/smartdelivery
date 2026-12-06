"""Read-only financial selectors and aggregations (02_DB_SCHEMA.md §8, 03_FSM §6.3, §7.3).

All monetary values are strictly `Decimal` quantized with `ROUND_HALF_UP` via
`core.money.q2()`. Balances and courier cash-on-hand are NEVER stored as mutable
columns — they are always computed by aggregating the immutable `LedgerEntry` log.
"""

from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

from django.db.models import Count, F, Q, QuerySet, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from accounts.models import CourierProfile, User
from catalog.models import Venue
from core.models import PlatformSettings
from core.money import MONEY_ZERO, q2
from core.timeutils import KYIV_TZ
from finance.models import (
    CASH_ENTRY_TYPES,
    ClientDebt,
    DebtStatus,
    LedgerEntry,
    LedgerEntryType,
    OrderSettlement,
    SettlementOutcome,
)
from orders.constants import OrderStatus
from orders.models import Order


def _resolve_id(obj_or_id: Any) -> int:
    """Extract integer primary key from a model instance or raw int ID."""
    if isinstance(obj_or_id, int) and not isinstance(obj_or_id, bool):
        return obj_or_id
    pk = getattr(obj_or_id, "pk", None)
    if pk is None:
        raise ValueError(f"Очікується збережений об'єкт або числовий ID, отримано: {obj_or_id!r}")
    return int(pk)


def _normalize_period_bound(value: datetime | date | None) -> datetime | None:
    """Normalize a half-open period boundary `[date_from, date_to)` to Europe/Kyiv aware datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if timezone.is_naive(value):
            return value.replace(tzinfo=KYIV_TZ)
        return value
    return datetime.combine(value, time.min, tzinfo=KYIV_TZ)


def _apply_period_filter(
    qs: QuerySet,
    field_name: str,
    date_from: datetime | date | None,
    date_to: datetime | date | None,
) -> QuerySet:
    """Apply half-open `[date_from, date_to)` filtering on `field_name`."""
    start_dt = _normalize_period_bound(date_from)
    end_dt = _normalize_period_bound(date_to)
    if start_dt is not None:
        qs = qs.filter(**{f"{field_name}__gte": start_dt})
    if end_dt is not None:
        qs = qs.filter(**{f"{field_name}__lt": end_dt})
    return qs


# ---------------------------------------------------------------------------
# Partner (Venue) Selectors
# ---------------------------------------------------------------------------


def get_venue_balance(venue: Venue | int) -> Decimal:
    """Compute partner (venue) current balance: B_v = SUM(amount) WHERE venue_id = :v.

    Uses partial index `finance_ledger_venue_idx` (venue_id, created_at) WHERE venue_id IS NOT NULL.
    """
    venue_id = _resolve_id(venue)
    raw = LedgerEntry.objects.filter(venue_id=venue_id).aggregate(
        total=Coalesce(Sum("amount"), MONEY_ZERO)
    )["total"]
    return q2(raw)


def get_venue_ledger(
    venue: Venue | int,
    date_from: datetime | date | None = None,
    date_to: datetime | date | None = None,
) -> QuerySet[LedgerEntry]:
    """Return venue ledger history newest-first for optional half-open period [date_from, date_to)."""
    venue_id = _resolve_id(venue)
    qs = (
        LedgerEntry.objects.filter(venue_id=venue_id)
        .select_related("order", "created_by", "reversal_of")
        .order_by("-created_at", "-id")
    )
    return _apply_period_filter(qs, "created_at", date_from, date_to)


def get_venue_financial_summary(
    venue: Venue | int,
    date_from: datetime | date | None = None,
    date_to: datetime | date | None = None,
) -> dict[str, Any]:
    """Compute partner financial summary over half-open period [date_from, date_to).

    Implements 03_FSM_AND_FINANCE.md §7.3:
    - balance: point-in-time B_v = SUM(amount) across entire venue ledger;
    - items_revenue: SUM(OrderSettlement.items_total) for venue orders in period;
    - commission_total: SUM(OrderSettlement.commission_amount) for venue orders in period;
    - accruals_total: SUM(partner_accrual amount, including reversals) in period;
    - payouts_total: -SUM(partner_payout amount, including reversals) in period.
    """
    venue_id = _resolve_id(venue)
    balance = get_venue_balance(venue_id)

    settlements_qs = _apply_period_filter(
        OrderSettlement.objects.filter(order__venue_id=venue_id),
        "created_at",
        date_from,
        date_to,
    )
    settlement_agg = settlements_qs.aggregate(
        items_revenue=Coalesce(Sum("items_total"), MONEY_ZERO),
        commission_total=Coalesce(Sum("commission_amount"), MONEY_ZERO),
        delivered_count=Count("id", filter=Q(outcome=SettlementOutcome.DELIVERED)),
        failed_count=Count("id", filter=Q(outcome=SettlementOutcome.DELIVERY_FAILED)),
    )

    ledger_qs = _apply_period_filter(
        LedgerEntry.objects.filter(venue_id=venue_id),
        "created_at",
        date_from,
        date_to,
    )
    ledger_agg = ledger_qs.aggregate(
        accruals_raw=Coalesce(
            Sum("amount", filter=Q(entry_type=LedgerEntryType.PARTNER_ACCRUAL)),
            MONEY_ZERO,
        ),
        payouts_raw=Coalesce(
            Sum("amount", filter=Q(entry_type=LedgerEntryType.PARTNER_PAYOUT)),
            MONEY_ZERO,
        ),
    )

    delivered_count = int(settlement_agg["delivered_count"] or 0)
    failed_count = int(settlement_agg["failed_count"] or 0)
    accruals_total = q2(ledger_agg["accruals_raw"])
    payouts_total = q2(-ledger_agg["payouts_raw"])

    return {
        "balance": balance,
        "items_revenue": q2(settlement_agg["items_revenue"]),
        "commission_total": q2(settlement_agg["commission_total"]),
        "accruals_total": accruals_total,
        "payouts_total": payouts_total,
        "delivered_count": delivered_count,
        "failed_count": failed_count,
        "orders_count": delivered_count + failed_count,
    }


# ---------------------------------------------------------------------------
# Courier Selectors
# ---------------------------------------------------------------------------


def get_courier_balance(courier: CourierProfile | int) -> Decimal:
    """Compute courier current balance: B_c = SUM(amount) WHERE courier_id = :c.

    Negative B_c indicates courier liability to the platform (unhanded cash exceeding
    earned delivery fees). Satisfies identity B_c = Earn_c - Payout_c - Cash_c.
    """
    courier_id = _resolve_id(courier)
    raw = LedgerEntry.objects.filter(courier_id=courier_id).aggregate(
        total=Coalesce(Sum("amount"), MONEY_ZERO)
    )["total"]
    return q2(raw)


def get_courier_cash_on_hand(courier: CourierProfile | int) -> Decimal:
    """Compute courier cash on hand: Cash_c = -SUM(amount) over cash entry types.

    Covered by PostgreSQL index `finance_ledger_courier_cover_idx`
    `(courier_id, entry_type) INCLUDE (amount) WHERE courier_id IS NOT NULL`
    so cash-limit checks during queue rendering and T6 accept perform index-only scans.
    """
    courier_id = _resolve_id(courier)
    raw = LedgerEntry.objects.filter(
        courier_id=courier_id,
        entry_type__in=CASH_ENTRY_TYPES,
    ).aggregate(total=Coalesce(Sum("amount"), MONEY_ZERO))["total"]
    return q2(-raw)


def get_courier_ledger(
    courier: CourierProfile | int,
    date_from: datetime | date | None = None,
    date_to: datetime | date | None = None,
) -> QuerySet[LedgerEntry]:
    """Return courier ledger history newest-first for optional half-open period [date_from, date_to)."""
    courier_id = _resolve_id(courier)
    qs = (
        LedgerEntry.objects.filter(courier_id=courier_id)
        .select_related("order", "created_by", "reversal_of")
        .order_by("-created_at", "-id")
    )
    return _apply_period_filter(qs, "created_at", date_from, date_to)


def get_courier_financial_summary(
    courier: CourierProfile | int,
    date_from: datetime | date | None = None,
    date_to: datetime | date | None = None,
) -> dict[str, Any]:
    """Compute courier financial summary over half-open period [date_from, date_to).

    Implements 03_FSM_AND_FINANCE.md §§6.3 & 7.3:
    - balance (point-in-time B_c), cash_on_hand (point-in-time Cash_c), cash_limit, cash_limit_reached;
    - earnings_total: SUM(courier_earning) in period (including reversals);
    - payouts_total: -SUM(courier_payout) in period (including reversals);
    - cash_collected_total: -SUM(courier_cash_collected) in period;
    - cash_handover_total: SUM(courier_cash_handover) in period;
    - delivered_count and failed_count from OrderSettlement in period (separate counts).
    """
    courier_id = _resolve_id(courier)
    platform_settings = PlatformSettings.load()
    balance = get_courier_balance(courier_id)
    cash_on_hand = get_courier_cash_on_hand(courier_id)
    cash_limit = q2(platform_settings.courier_cash_limit)

    ledger_qs = _apply_period_filter(
        LedgerEntry.objects.filter(courier_id=courier_id),
        "created_at",
        date_from,
        date_to,
    )
    ledger_agg = ledger_qs.aggregate(
        earnings_raw=Coalesce(
            Sum("amount", filter=Q(entry_type=LedgerEntryType.COURIER_EARNING)),
            MONEY_ZERO,
        ),
        payouts_raw=Coalesce(
            Sum("amount", filter=Q(entry_type=LedgerEntryType.COURIER_PAYOUT)),
            MONEY_ZERO,
        ),
        cash_collected_raw=Coalesce(
            Sum("amount", filter=Q(entry_type=LedgerEntryType.COURIER_CASH_COLLECTED)),
            MONEY_ZERO,
        ),
        cash_handover_raw=Coalesce(
            Sum("amount", filter=Q(entry_type=LedgerEntryType.COURIER_CASH_HANDOVER)),
            MONEY_ZERO,
        ),
    )

    settlements_qs = _apply_period_filter(
        OrderSettlement.objects.filter(order__courier_id=courier_id),
        "created_at",
        date_from,
        date_to,
    )
    settlement_agg = settlements_qs.aggregate(
        delivered_count=Count("id", filter=Q(outcome=SettlementOutcome.DELIVERED)),
        failed_count=Count("id", filter=Q(outcome=SettlementOutcome.DELIVERY_FAILED)),
    )

    delivered_count = int(settlement_agg["delivered_count"] or 0)
    failed_count = int(settlement_agg["failed_count"] or 0)

    return {
        "balance": balance,
        "cash_on_hand": cash_on_hand,
        "cash_limit": cash_limit,
        "cash_limit_reached": cash_on_hand >= cash_limit,
        "earnings_total": q2(ledger_agg["earnings_raw"]),
        "payouts_total": q2(-ledger_agg["payouts_raw"]),
        "cash_collected_total": q2(-ledger_agg["cash_collected_raw"]),
        "cash_handover_total": q2(ledger_agg["cash_handover_raw"]),
        "delivered_count": delivered_count,
        "failed_count": failed_count,
        "total_completed": delivered_count + failed_count,
    }


# ---------------------------------------------------------------------------
# Client Debt Selectors
# ---------------------------------------------------------------------------


def has_open_debt(client: User | int) -> bool:
    """Return True if the client currently has any open unpaid debt.

    Backed by partial index `finance_debt_open_client_idx` (client_id) WHERE status = 'open'.
    """
    client_id = _resolve_id(client)
    return ClientDebt.objects.filter(
        client_id=client_id,
        status=DebtStatus.OPEN,
    ).exists()


def get_client_debts(client: User | int) -> QuerySet[ClientDebt]:
    """Return all debt records for a client newest-first (for client profile screen)."""
    client_id = _resolve_id(client)
    return (
        ClientDebt.objects.filter(client_id=client_id)
        .select_related("order", "order__venue", "closed_by")
        .order_by("-created_at", "-id")
    )


def get_client_open_debt_total(client: User | int) -> Decimal:
    """Return total open debt amount for a client."""
    client_id = _resolve_id(client)
    raw = ClientDebt.objects.filter(
        client_id=client_id,
        status=DebtStatus.OPEN,
    ).aggregate(total=Coalesce(Sum("amount"), MONEY_ZERO))["total"]
    return q2(raw)


# ---------------------------------------------------------------------------
# Platform (Admin) Summary Selector
# ---------------------------------------------------------------------------


def get_platform_summary(
    date_from: datetime | date | None = None,
    date_to: datetime | date | None = None,
) -> dict[str, Any]:
    """Compute platform-wide financial metrics for half-open period [date_from, date_to).

    Implements 03_FSM_AND_FINANCE.md §7.3 (and TZ §4.1.5.3):
    - orders_by_status: COUNT(*) GROUP BY status for orders with created_at in period;
    - orders_volume: SUM(items_total + delivery_fee) of OrderSettlement in period;
    - commission_total: SUM(commission_amount) of OrderSettlement in period;
    - payouts_total: -SUM(partner_payout) - SUM(courier_payout) in period;
    - cash_on_hand_total: current point-in-time SUM(Cash_c) across all couriers;
    - open_debt_total: current point-in-time SUM(amount) of open ClientDebt;
    - written_off_debt_total: SUM(amount) of written_off ClientDebt with closed_at in period;
    - paid_debt_total: SUM(amount) of paid ClientDebt with closed_at in period;
    - net_platform_result: commission_total - written_off_debt_total.
    """
    orders_qs = _apply_period_filter(Order.objects.all(), "created_at", date_from, date_to)
    status_rows = orders_qs.values("status").annotate(cnt=Count("id"))
    orders_by_status: dict[str, int] = {status: 0 for status in OrderStatus.values}
    for row in status_rows:
        orders_by_status[row["status"]] = int(row["cnt"])
    orders_total = sum(orders_by_status.values())

    settlements_qs = _apply_period_filter(
        OrderSettlement.objects.all(),
        "created_at",
        date_from,
        date_to,
    )
    settlement_agg = settlements_qs.aggregate(
        orders_volume=Coalesce(Sum(F("items_total") + F("delivery_fee")), MONEY_ZERO),
        commission_total=Coalesce(Sum("commission_amount"), MONEY_ZERO),
        settlements_count=Count("id"),
    )

    payouts_qs = _apply_period_filter(
        LedgerEntry.objects.filter(
            entry_type__in=(
                LedgerEntryType.PARTNER_PAYOUT,
                LedgerEntryType.COURIER_PAYOUT,
            )
        ),
        "created_at",
        date_from,
        date_to,
    )
    payouts_agg = payouts_qs.aggregate(
        partner_payouts_raw=Coalesce(
            Sum("amount", filter=Q(entry_type=LedgerEntryType.PARTNER_PAYOUT)),
            MONEY_ZERO,
        ),
        courier_payouts_raw=Coalesce(
            Sum("amount", filter=Q(entry_type=LedgerEntryType.COURIER_PAYOUT)),
            MONEY_ZERO,
        ),
    )
    partner_payouts_total = q2(-payouts_agg["partner_payouts_raw"])
    courier_payouts_total = q2(-payouts_agg["courier_payouts_raw"])
    payouts_total = q2(partner_payouts_total + courier_payouts_total)

    # Point-in-time total cash currently held by all couriers.
    cash_raw = LedgerEntry.objects.filter(
        entry_type__in=CASH_ENTRY_TYPES
    ).aggregate(total=Coalesce(Sum("amount"), MONEY_ZERO))["total"]
    cash_on_hand_total = q2(-cash_raw)

    # Point-in-time open client debts.
    open_debt_agg = ClientDebt.objects.filter(status=DebtStatus.OPEN).aggregate(
        total=Coalesce(Sum("amount"), MONEY_ZERO),
        cnt=Count("id"),
    )

    # Period-filtered written-off and paid client debts (filtered by closed_at).
    written_off_agg = _apply_period_filter(
        ClientDebt.objects.filter(status=DebtStatus.WRITTEN_OFF),
        "closed_at",
        date_from,
        date_to,
    ).aggregate(
        total=Coalesce(Sum("amount"), MONEY_ZERO),
        cnt=Count("id"),
    )
    paid_debt_agg = _apply_period_filter(
        ClientDebt.objects.filter(status=DebtStatus.PAID),
        "closed_at",
        date_from,
        date_to,
    ).aggregate(
        total=Coalesce(Sum("amount"), MONEY_ZERO),
        cnt=Count("id"),
    )

    commission_total = q2(settlement_agg["commission_total"])
    written_off_debt_total = q2(written_off_agg["total"])

    return {
        "orders_by_status": orders_by_status,
        "orders_total": orders_total,
        "settlements_count": int(settlement_agg["settlements_count"] or 0),
        "orders_volume": q2(settlement_agg["orders_volume"]),
        "commission_total": commission_total,
        "partner_payouts_total": partner_payouts_total,
        "courier_payouts_total": courier_payouts_total,
        "payouts_total": payouts_total,
        "cash_on_hand_total": cash_on_hand_total,
        "open_debt_total": q2(open_debt_agg["total"]),
        "open_debt_count": int(open_debt_agg["cnt"] or 0),
        "written_off_debt_total": written_off_debt_total,
        "written_off_debt_count": int(written_off_agg["cnt"] or 0),
        "paid_debt_total": q2(paid_debt_agg["total"]),
        "paid_debt_count": int(paid_debt_agg["cnt"] or 0),
        "net_platform_result": q2(commission_total - written_off_debt_total),
    }
