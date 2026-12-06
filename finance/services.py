"""Financial accounting, cash settlement, payout, reversal, and debt services.

Implements docs/03_FSM_AND_FINANCE.md §§6–8 and docs/02_DB_SCHEMA.md §9.5 strictly:
- Every financial write runs inside `transaction.atomic()` with explicit row locks.
- Global lock order (`CourierProfile -> Order -> ClientProfile`; `Venue` isolated)
  is preserved across all flows so deadlocks are structurally impossible.
- All monetary arithmetic uses `Decimal` quantized with `ROUND_HALF_UP` via
  `core.money.q2()` (passing `float` raises `TypeError`).
- Ledger entries are append-only; corrections are exclusively mirror reversals
  via `reverse_entry()`.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from django.db import IntegrityError, transaction
from django.utils import timezone

from accounts.models import ClientProfile, CourierProfile, User, UserRole
from catalog.models import Venue
from core.exceptions import DomainError, ValidationFailed
from core.money import MAX_MONEY_AMOUNT, MONEY_ZERO, MoneyInput, q2
from finance.models import (
    ClientDebt,
    DebtCloseMethod,
    DebtStatus,
    LedgerEntry,
    LedgerEntryType,
    OrderSettlement,
    SettlementOutcome,
)
from finance.selectors import (
    get_courier_balance,
    get_courier_cash_on_hand,
    get_venue_balance,
)
from orders.constants import OrderStatus, PaymentMethod
from orders.models import Order

MAX_MEMO_LENGTH = 500
HUNDRED = Decimal("100")


class DebtAlreadyClosed(ValidationFailed):
    """Raised when an operation attempts to close a debt that is no longer open."""

    default_code = "debt_already_closed"
    default_message = "Борг уже закрито."
    http_status = 409


# ---------------------------------------------------------------------------
# Internal Validation & Locking Helpers
# ---------------------------------------------------------------------------


def _resolve_id(obj_or_id: Any) -> int:
    if isinstance(obj_or_id, int) and not isinstance(obj_or_id, bool):
        return obj_or_id
    pk = getattr(obj_or_id, "pk", None)
    if pk is None:
        raise ValidationFailed("Некоректний ідентифікатор запису.")
    return int(pk)


def _assert_admin_user(user: User) -> None:
    if not user.is_authenticated or not user.is_active or user.role != UserRole.ADMIN:
        raise DomainError(
            "Ця фінансова операція доступна лише адміністратору.",
            code="forbidden",
            http_status=403,
        )


def _assert_client_user(user: User) -> None:
    if not user.is_authenticated or not user.is_active or user.role != UserRole.CLIENT:
        raise DomainError(
            "Погашення заборгованості доступне лише для активного клієнта.",
            code="forbidden",
            http_status=403,
        )


def _parse_money(value: MoneyInput, *, field_label: str = "Сума") -> Decimal:
    """Strictly parse, quantize, and bound a monetary input to NUMERIC(10,2)."""
    try:
        amount = q2(value)
    except ValueError as exc:
        raise ValidationFailed(f"Поле «{field_label}» має некоректне числове значення.") from exc
    if abs(amount) > MAX_MONEY_AMOUNT:
        raise ValidationFailed(
            f"Поле «{field_label}» перевищує максимально допустиме значення ({MAX_MONEY_AMOUNT} грн)."
        )
    return amount


def _clean_memo(text: str | None, *, required: bool = False, required_message: str = "") -> str:
    cleaned = (text or "").strip()
    if required and not cleaned:
        raise ValidationFailed(required_message or "Необхідно вказати причину операції.")
    if len(cleaned) > MAX_MEMO_LENGTH:
        raise ValidationFailed(
            f"Коментар не повинен перевищувати {MAX_MEMO_LENGTH} символів."
        )
    return cleaned


def _lock_venue(venue: Venue | int) -> Venue:
    """Lock Venue row (`SELECT ... FOR UPDATE`) to serialize partner payouts."""
    venue_id = _resolve_id(venue)
    locked = Venue.objects.select_for_update().filter(pk=venue_id).first()
    if locked is None:
        raise ValidationFailed("Заклад не знайдено.")
    return locked


def _lock_courier_profile(courier: CourierProfile | int) -> CourierProfile:
    """Lock CourierProfile (`FOR NO KEY UPDATE`) to serialize courier ledger ops.

    Matches `orders.services._lock_courier_profile`: provides full mutual exclusion
    against T6/T10/T11/T13/T14, offline switches, payouts, and cash handovers
    without blocking PostgreSQL's implicit `FOR KEY SHARE` FK checks.
    """
    courier_id = _resolve_id(courier)
    locked = (
        CourierProfile.objects.select_for_update(no_key=True)
        .filter(pk=courier_id)
        .first()
    )
    if locked is None:
        raise ValidationFailed("Профіль кур'єра не знайдено.")
    return locked


def _lock_client_profile(client_id: int) -> ClientProfile:
    """Lock ClientProfile (`SELECT ... FOR UPDATE`) to serialize checkout & debt flows."""
    profile = ClientProfile.objects.select_for_update().filter(pk=client_id).first()
    if profile is None:
        ClientProfile.objects.get_or_create(user_id=client_id)
        profile = ClientProfile.objects.select_for_update().get(pk=client_id)
    return profile


# ---------------------------------------------------------------------------
# Order Settlement & Debt Opening (Invoked inside T13 / T14)
# ---------------------------------------------------------------------------


def settle_order(order: Order, actor: User) -> OrderSettlement:
    """Create immutable OrderSettlement and signed LedgerEntry rows for T13 / T14.

    Zero-remainder distribution algorithm (03_FSM_AND_FINANCE.md §6.1):
        I = order.items_total
        D = order.delivery_fee
        p = order.commission_percent  (snapshot fixed at checkout)
        commission = round_half_up(I * p / 100, 0.01)
        partner    = I - commission
        courier    = D
        Invariant: partner + courier + commission == I + D (exact, no remainder)

    Ledger entries generated under a shared `operation_id`:
    - `partner_accrual` (+partner) for both T13 and T14 (when partner > 0);
    - `courier_earning` (+courier) for both T13 and T14 (when courier > 0);
    - `courier_cash_collected` (-(I + D)) ONLY for T13 (`delivered`) with `cash`.
      For T14 (`delivery_failed`) cash is NOT collected by the courier; a ClientDebt
      is opened separately via `open_client_debt(order)`.

    Duplicate calls for the same order are rejected by DB unique constraints
    (`OrderSettlement.order` and partial unique `finance_ledger_order_type_unique`).
    """
    if order.status not in (OrderStatus.DELIVERED, OrderStatus.DELIVERY_FAILED):
        raise ValidationFailed(
            "Фінансовий розрахунок можливий лише для доставленого або невдалого замовлення."
        )
    if order.courier_id is None:
        raise ValidationFailed(
            "Неможливо провести фінансовий розрахунок без призначеного кур'єра."
        )

    items_total = q2(order.items_total)
    delivery_fee = q2(order.delivery_fee)
    commission_percent = q2(order.commission_percent)

    # Exact server-side commission & zero-remainder split (ROUND_HALF_UP to 0.01).
    commission_amount = q2(items_total * commission_percent / HUNDRED)
    partner_amount = q2(items_total - commission_amount)
    courier_amount = delivery_fee

    # Defensive assertion: partner + courier + commission must exactly equal I + D.
    order_total = q2(items_total + delivery_fee)
    assert partner_amount + courier_amount + commission_amount == order_total

    outcome = (
        SettlementOutcome.DELIVERED
        if order.status == OrderStatus.DELIVERED
        else SettlementOutcome.DELIVERY_FAILED
    )
    is_cash_delivered = (
        order.payment_method == PaymentMethod.CASH
        and outcome == SettlementOutcome.DELIVERED
    )
    cash_collected = order_total if is_cash_delivered else MONEY_ZERO

    with transaction.atomic():
        settlement = OrderSettlement.objects.create(
            order=order,
            outcome=outcome,
            payment_method=order.payment_method,
            items_total=items_total,
            delivery_fee=delivery_fee,
            commission_percent=commission_percent,
            commission_amount=commission_amount,
            partner_amount=partner_amount,
            courier_amount=courier_amount,
            cash_collected=cash_collected,
        )

        # Shared operation_id binds all ledger entries created by this finalization.
        op_id = uuid.uuid4()
        order_memo = f"Нарахування за замовленням №{order.pk}"

        if partner_amount > MONEY_ZERO:
            LedgerEntry.objects.create(
                operation_id=op_id,
                entry_type=LedgerEntryType.PARTNER_ACCRUAL,
                venue_id=order.venue_id,
                amount=partner_amount,
                order=order,
                created_by=actor,
                memo=order_memo,
            )

        if courier_amount > MONEY_ZERO:
            LedgerEntry.objects.create(
                operation_id=op_id,
                entry_type=LedgerEntryType.COURIER_EARNING,
                courier_id=order.courier_id,
                amount=courier_amount,
                order=order,
                created_by=actor,
                memo=f"Винагорода за доставку замовлення №{order.pk}",
            )

        # courier_cash_collected is recorded ONLY when cash was physically collected (T13 cash).
        if is_cash_delivered and cash_collected > MONEY_ZERO:
            LedgerEntry.objects.create(
                operation_id=op_id,
                entry_type=LedgerEntryType.COURIER_CASH_COLLECTED,
                courier_id=order.courier_id,
                amount=-cash_collected,
                order=order,
                created_by=actor,
                memo=f"Отримано готівку за замовленням №{order.pk}",
            )

    return settlement


def open_client_debt(order: Order) -> ClientDebt:
    """Open an unpaid ClientDebt for a failed cash delivery (T14 cash).

    Concurrency safety (02_DB_SCHEMA.md §9.5, 03_FSM_AND_FINANCE.md §8 #11):
    Acquires `ClientProfile FOR UPDATE` BEFORE inserting `ClientDebt`, obeying
    the global lock order `CourierProfile -> Order -> ClientProfile`. Because
    `orders.checkout_services.create_order_from_cart` also locks `ClientProfile`,
    a concurrent checkout is strictly serialized: either it commits before T14
    opens the debt, or it sees the open debt and is blocked with `OpenDebtError`.
    """
    if (
        order.status != OrderStatus.DELIVERY_FAILED
        or order.payment_method != PaymentMethod.CASH
    ):
        raise ValidationFailed(
            "Заборгованість клієнта створюється лише при невдалій доставці готівкового замовлення."
        )

    debt_amount = q2(q2(order.items_total) + q2(order.delivery_fee))

    with transaction.atomic():
        # Lock ClientProfile last in the global order (CourierProfile -> Order -> ClientProfile).
        _lock_client_profile(order.client_id)

        return ClientDebt.objects.create(
            client_id=order.client_id,
            order=order,
            amount=debt_amount,
            status=DebtStatus.OPEN,
        )


# ---------------------------------------------------------------------------
# Payouts, Cash Handovers, Netting & Reversals (Admin Operations)
# ---------------------------------------------------------------------------


def record_partner_payout(
    venue: Venue | int,
    amount: MoneyInput,
    admin: User,
    memo: str = "",
) -> LedgerEntry:
    """Record a partner payout (`-amount`) after locking Venue and checking `0 < a <= B_v`."""
    _assert_admin_user(admin)
    payout_amount = _parse_money(amount, field_label="Сума виплати")
    if payout_amount <= MONEY_ZERO:
        raise ValidationFailed("Сума виплати партнеру має бути більшою за 0.")
    cleaned_memo = _clean_memo(memo)

    with transaction.atomic():
        locked_venue = _lock_venue(venue)
        current_balance = get_venue_balance(locked_venue)
        if payout_amount > current_balance:
            raise ValidationFailed(
                f"Сума виплати ({payout_amount:.2f} грн) перевищує доступний баланс "
                f"закладу ({current_balance:.2f} грн)."
            )
        return LedgerEntry.objects.create(
            entry_type=LedgerEntryType.PARTNER_PAYOUT,
            venue=locked_venue,
            amount=-payout_amount,
            created_by=admin,
            memo=cleaned_memo or "Виплата партнеру",
        )


def record_courier_payout(
    courier: CourierProfile | int,
    amount: MoneyInput,
    admin: User,
    memo: str = "",
) -> LedgerEntry:
    """Record a courier payout (`-amount`) after locking CourierProfile and checking `0 < a <= B_c`."""
    _assert_admin_user(admin)
    payout_amount = _parse_money(amount, field_label="Сума виплати")
    if payout_amount <= MONEY_ZERO:
        raise ValidationFailed("Сума виплати кур'єру має бути більшою за 0.")
    cleaned_memo = _clean_memo(memo)

    with transaction.atomic():
        locked_courier = _lock_courier_profile(courier)
        current_balance = get_courier_balance(locked_courier)
        if payout_amount > current_balance:
            raise ValidationFailed(
                f"Сума виплати ({payout_amount:.2f} грн) перевищує доступний баланс "
                f"кур'єра ({current_balance:.2f} грн)."
            )
        return LedgerEntry.objects.create(
            entry_type=LedgerEntryType.COURIER_PAYOUT,
            courier=locked_courier,
            amount=-payout_amount,
            created_by=admin,
            memo=cleaned_memo or "Виплата кур'єру",
        )


def accept_courier_cash(
    courier: CourierProfile | int,
    amount: MoneyInput,
    admin: User,
    memo: str = "",
) -> LedgerEntry:
    """Accept courier cash handover (`+amount`) after checking `0 < h <= Cash_c`."""
    _assert_admin_user(admin)
    handover_amount = _parse_money(amount, field_label="Сума приймання готівки")
    if handover_amount <= MONEY_ZERO:
        raise ValidationFailed("Сума приймання готівки має бути більшою за 0.")
    cleaned_memo = _clean_memo(memo)

    with transaction.atomic():
        locked_courier = _lock_courier_profile(courier)
        cash_on_hand = get_courier_cash_on_hand(locked_courier)
        if handover_amount > cash_on_hand:
            raise ValidationFailed(
                f"Сума приймання готівки ({handover_amount:.2f} грн) перевищує готівку "
                f"на руках у кур'єра ({cash_on_hand:.2f} грн)."
            )
        return LedgerEntry.objects.create(
            entry_type=LedgerEntryType.COURIER_CASH_HANDOVER,
            courier=locked_courier,
            amount=handover_amount,
            created_by=admin,
            memo=cleaned_memo or "Приймання готівки від кур'єра",
        )


def accept_cash_with_netting(
    courier: CourierProfile | int,
    counted: MoneyInput,
    retained: MoneyInput,
    admin: User,
    memo: str = "",
) -> tuple[LedgerEntry, LedgerEntry | None]:
    """Accept courier cash with simultaneous fee netting in a single atomic transaction.

    Implements 03_FSM_AND_FINANCE.md §§6.3 and 7(в2):
    - `m = counted` (physically handed cash, m >= 0)
    - `r = retained` (earned fee retained by courier out of collected cash, r >= 0)
    - `h = m + r` (total accounted cash handover)
    - Validation invariants under `CourierProfile FOR NO KEY UPDATE`:
        1. `0 < h <= Cash_c`
        2. `0 <= r <= B_c + h`
    - Creates `courier_cash_handover (+h)` and, ONLY when `r > 0`, `courier_payout (-r)`,
      both sharing a single `operation_id`. When `retained == 0`, NO `courier_payout`
      row is created because PostgreSQL enforces `CHECK (amount <> 0)`.
    """
    _assert_admin_user(admin)
    counted_amount = _parse_money(counted, field_label="Фізично передано готівки")
    retained_amount = _parse_money(retained, field_label="Утримано винагороди")
    cleaned_memo = _clean_memo(memo)

    if counted_amount < MONEY_ZERO:
        raise ValidationFailed("Фізично передана сума готівки не може бути від'ємною.")
    if retained_amount < MONEY_ZERO:
        raise ValidationFailed("Сума утриманої винагороди не може бути від'ємною.")

    total_handover = q2(counted_amount + retained_amount)
    if total_handover <= MONEY_ZERO:
        raise ValidationFailed(
            "Загальна сума здачі готівки (передано + утримано) має бути більшою за 0."
        )

    with transaction.atomic():
        locked_courier = _lock_courier_profile(courier)
        cash_on_hand = get_courier_cash_on_hand(locked_courier)
        balance_before = get_courier_balance(locked_courier)

        if total_handover > cash_on_hand:
            raise ValidationFailed(
                f"Облікова сума здачі готівки ({total_handover:.2f} грн) перевищує готівку "
                f"на руках у кур'єра ({cash_on_hand:.2f} грн)."
            )

        balance_after_handover = q2(balance_before + total_handover)
        # Retaining a positive fee requires sufficient balance after accounting for handover;
        # when retained == 0 (pure partial cash handover), no payout entry is created.
        if retained_amount > MONEY_ZERO and retained_amount > balance_after_handover:
            raise ValidationFailed(
                f"Сума утриманої винагороди ({retained_amount:.2f} грн) перевищує доступний "
                f"баланс кур'єра після здачі готівки ({balance_after_handover:.2f} грн)."
            )

        op_id = uuid.uuid4()
        handover_memo = (
            cleaned_memo
            if cleaned_memo
            else (
                f"Здача готівки із взаємозаліком (передано {counted_amount:.2f} грн, "
                f"утримано {retained_amount:.2f} грн)"
                if retained_amount > MONEY_ZERO
                else f"Приймання готівки від кур'єра ({counted_amount:.2f} грн)"
            )
        )
        handover_entry = LedgerEntry.objects.create(
            operation_id=op_id,
            entry_type=LedgerEntryType.COURIER_CASH_HANDOVER,
            courier=locked_courier,
            amount=total_handover,
            created_by=admin,
            memo=handover_memo,
        )

        # CRITICAL: Never insert a zero-amount payout row (CHECK amount <> 0).
        payout_entry: LedgerEntry | None = None
        if retained_amount > MONEY_ZERO:
            payout_memo = (
                cleaned_memo
                if cleaned_memo
                else f"Утримання винагороди при здачі готівки ({retained_amount:.2f} грн)"
            )
            payout_entry = LedgerEntry.objects.create(
                operation_id=op_id,
                entry_type=LedgerEntryType.COURIER_PAYOUT,
                courier=locked_courier,
                amount=-retained_amount,
                created_by=admin,
                memo=payout_memo,
            )

    return handover_entry, payout_entry


def reverse_entry(
    entry_id: int | LedgerEntry,
    admin: User,
    reason: str,
) -> LedgerEntry:
    """Append an exact mirror reversal entry for a mistaken ledger entry (admin only).

    Rules (03_FSM_AND_FINANCE.md §§6.2–6.3, 7(е), 02_DB_SCHEMA.md §7.2):
    - Admin only; non-empty `reason` is mandatory.
    - Reversal entries themselves cannot be reversed.
    - Each original entry can be reversed at most once (`UNIQUE(reversal_of_id)`).
    - Mirrors `(entry_type, venue_id, courier_id, order_id)` with `-original.amount`
      (double-checked by PostgreSQL trigger `finance_ledger_reversal_guard`).
    - Does not check account balance because reversal restores the prior accounting state.
    """
    _assert_admin_user(admin)
    cleaned_reason = _clean_memo(
        reason,
        required=True,
        required_message="Для сторнування проводки необхідно вказати причину.",
    )
    target_id = _resolve_id(entry_id)

    with transaction.atomic():
        original = LedgerEntry.objects.filter(pk=target_id).first()
        if original is None:
            raise ValidationFailed("Фінансову проводку не знайдено.")

        # Serialize against concurrent payouts/handovers on the same account.
        if original.venue_id is not None:
            _lock_venue(original.venue_id)
        elif original.courier_id is not None:
            _lock_courier_profile(original.courier_id)

        if original.reversal_of_id is not None:
            raise ValidationFailed("Сторнувальну проводку не можна сторнувати повторно.")

        if LedgerEntry.objects.filter(reversal_of_id=original.pk).exists():
            raise ValidationFailed("Цю проводку вже було сторновано.")

        try:
            with transaction.atomic():
                return LedgerEntry.objects.create(
                    entry_type=original.entry_type,
                    venue_id=original.venue_id,
                    courier_id=original.courier_id,
                    order_id=original.order_id,
                    amount=-original.amount,
                    reversal_of=original,
                    created_by=admin,
                    memo=cleaned_reason,
                )
        except IntegrityError as exc:
            if LedgerEntry.objects.filter(reversal_of_id=original.pk).exists():
                raise ValidationFailed("Цю проводку вже було сторновано.") from exc
            raise


# ---------------------------------------------------------------------------
# Client Debt Closure (3 Methods via Conditional UPDATE ... WHERE status='open')
# ---------------------------------------------------------------------------


def pay_debt_by_client(
    debt_id: int | ClientDebt,
    user: User,
    *,
    now: datetime | None = None,
) -> ClientDebt:
    """Close an open client debt via demonstrative client card payment.

    Concurrency (02_DB_SCHEMA.md §9.5, 03_FSM §8 #12):
    - Locks `ClientProfile FOR UPDATE` to coordinate with checkout.
    - Uses conditional `UPDATE ... WHERE id=:id AND status='open'` so a concurrent
      admin manual close or write-off can succeed at most once (0 rows -> DebtAlreadyClosed).
    """
    _assert_client_user(user)
    target_id = _resolve_id(debt_id)
    current_time = now or timezone.now()

    with transaction.atomic():
        _lock_client_profile(user.pk)

        debt = ClientDebt.objects.only("id", "client_id", "status").filter(pk=target_id).first()
        if debt is None:
            raise ValidationFailed("Заборгованість не знайдено.")
        if debt.client_id != user.pk:
            raise DomainError(
                "Недостатньо прав для погашення чужої заборгованості.",
                code="forbidden",
                http_status=403,
            )

        updated = ClientDebt.objects.filter(
            pk=target_id,
            client_id=user.pk,
            status=DebtStatus.OPEN,
        ).update(
            status=DebtStatus.PAID,
            closed_at=current_time,
            closed_by=user,
            close_method=DebtCloseMethod.CLIENT_CARD_DEMO,
            close_reason="Демонстраційна оплата карткою клієнтом",
        )
        if updated == 0:
            raise DebtAlreadyClosed()

        return ClientDebt.objects.select_related("order", "order__venue").get(pk=target_id)


def close_debt_by_admin(
    debt_id: int | ClientDebt,
    admin: User,
    note: str = "",
    *,
    now: datetime | None = None,
) -> ClientDebt:
    """Manually mark an open client debt as paid outside the system (admin only).

    Uses atomic conditional `UPDATE ... WHERE id=:id AND status='open'` (0 rows -> DebtAlreadyClosed).
    """
    _assert_admin_user(admin)
    target_id = _resolve_id(debt_id)
    cleaned_note = _clean_memo(note)
    current_time = now or timezone.now()

    with transaction.atomic():
        if not ClientDebt.objects.filter(pk=target_id).exists():
            raise ValidationFailed("Заборгованість не знайдено.")

        updated = ClientDebt.objects.filter(
            pk=target_id,
            status=DebtStatus.OPEN,
        ).update(
            status=DebtStatus.PAID,
            closed_at=current_time,
            closed_by=admin,
            close_method=DebtCloseMethod.ADMIN_MANUAL,
            close_reason=cleaned_note,
        )
        if updated == 0:
            raise DebtAlreadyClosed()

        return ClientDebt.objects.select_related("order", "order__venue").get(pk=target_id)


def write_off_debt(
    debt_id: int | ClientDebt,
    admin: User,
    reason: str,
    *,
    now: datetime | None = None,
) -> ClientDebt:
    """Write off an open client debt as platform loss (admin only, mandatory reason).

    Uses atomic conditional `UPDATE ... WHERE id=:id AND status='open'` (0 rows -> DebtAlreadyClosed).
    """
    _assert_admin_user(admin)
    target_id = _resolve_id(debt_id)
    cleaned_reason = _clean_memo(
        reason,
        required=True,
        required_message="Для списання заборгованості необхідно вказати причину.",
    )
    current_time = now or timezone.now()

    with transaction.atomic():
        if not ClientDebt.objects.filter(pk=target_id).exists():
            raise ValidationFailed("Заборгованість не знайдено.")

        updated = ClientDebt.objects.filter(
            pk=target_id,
            status=DebtStatus.OPEN,
        ).update(
            status=DebtStatus.WRITTEN_OFF,
            closed_at=current_time,
            closed_by=admin,
            close_method=DebtCloseMethod.ADMIN_WRITE_OFF,
            close_reason=cleaned_reason,
        )
        if updated == 0:
            raise DebtAlreadyClosed()

        return ClientDebt.objects.select_related("order", "order__venue").get(pk=target_id)


# ---------------------------------------------------------------------------
# Two-Way Financial Requests (C7: Partner Payout / Courier Payout / Cash Handover)
# ---------------------------------------------------------------------------


def _parse_positive_request_amount(raw_amount: Decimal | str | int) -> Decimal:
    from core.money import money

    try:
        parsed = money(raw_amount)
    except (TypeError, ValueError, ValidationFailed) as exc:
        raise ValidationFailed("Вкажіть коректну суму у гривнях.") from exc
    if parsed <= MONEY_ZERO:
        raise ValidationFailed("Сума заявки повинна бути більшою за 0.00 грн.")
    if parsed > MAX_MONEY_AMOUNT:
        raise ValidationFailed(
            f"Сума заявки перевищує максимально допустиму межу ({MAX_MONEY_AMOUNT} грн)."
        )
    return parsed


@transaction.atomic
def create_partner_payout_request(
    partner_user: User,
    *,
    amount: Decimal | str | int,
    payment_details: str = "",
):
    """Partner submits a payout request without mutating append-only LedgerEntry (C7)."""
    from finance.models import FinanceRequest, FinanceRequestStatus, FinanceRequestType

    if (
        not partner_user.is_authenticated
        or not partner_user.is_active
        or partner_user.role != UserRole.PARTNER
        or not partner_user.is_verified
    ):
        raise DomainError(
            "Запит на виплату закладу доступний лише верифікованому партнеру.",
            code="forbidden",
            http_status=403,
        )
    venue = Venue.objects.select_for_update().filter(owner=partner_user).first()
    if venue is None:
        raise ValidationFailed("Для вашого облікового запису не налаштовано заклад.")

    parsed_amount = _parse_positive_request_amount(amount)
    balance = get_venue_balance(venue)
    if parsed_amount > balance:
        raise ValidationFailed(
            f"Запитана сума ({parsed_amount:.2f} грн) перевищує доступний баланс закладу "
            f"({balance:.2f} грн)."
        )

    details = (payment_details or venue.payout_details or "").strip()
    if not details:
        raise ValidationFailed(
            "Вкажіть реквізити для переказу (IBAN або номер картки) у заявці чи профілі закладу."
        )
    if len(details) > 200:
        raise ValidationFailed("Реквізити не повинні перевищувати 200 символів.")

    if FinanceRequest.objects.filter(
        requester=partner_user,
        request_type=FinanceRequestType.PARTNER_PAYOUT,
        request_status=FinanceRequestStatus.PENDING,
    ).exists():
        raise ValidationFailed(
            "У вас уже є активна заявка на виплату, що очікує розгляду адміністратором."
        )

    try:
        return FinanceRequest.objects.create(
            requester=partner_user,
            venue=venue,
            request_type=FinanceRequestType.PARTNER_PAYOUT,
            amount=parsed_amount,
            payment_details=details,
            request_status=FinanceRequestStatus.PENDING,
        )
    except IntegrityError as exc:
        raise ValidationFailed(
            "У вас уже є активна заявка на виплату, що очікує розгляду адміністратором."
        ) from exc


@transaction.atomic
def create_courier_finance_request(
    courier_user: User,
    *,
    request_type: str,
    amount: Decimal | str | int,
    payment_details: str = "",
):
    """Courier submits a cash handover or payout request without touching LedgerEntry (C7)."""
    from finance.models import FinanceRequest, FinanceRequestStatus, FinanceRequestType

    if (
        not courier_user.is_authenticated
        or not courier_user.is_active
        or courier_user.role != UserRole.COURIER
        or not courier_user.is_verified
    ):
        raise DomainError(
            "Фінансові заявки кур'єра доступні лише верифікованому кур'єру.",
            code="forbidden",
            http_status=403,
        )
    if request_type not in {
        FinanceRequestType.COURIER_PAYOUT,
        FinanceRequestType.CASH_HANDOVER,
    }:
        raise ValidationFailed("Оберіть коректний тип заявки кур'єра.")

    profile = _lock_courier_profile(courier_user.pk)
    parsed_amount = _parse_positive_request_amount(amount)
    details = (payment_details or "").strip()

    if request_type == FinanceRequestType.COURIER_PAYOUT:
        balance = get_courier_balance(profile)
        if parsed_amount > balance:
            raise ValidationFailed(
                f"Запитана сума ({parsed_amount:.2f} грн) перевищує ваш доступний баланс "
                f"({balance:.2f} грн)."
            )
        if not details:
            details = (profile.payout_details or "").strip()
        if not details:
            raise ValidationFailed("Вкажіть реквізити (IBAN / картку) для отримання виплати.")
    else:
        cash_on_hand = get_courier_cash_on_hand(profile)
        if parsed_amount > cash_on_hand:
            raise ValidationFailed(
                f"Сума здачі готівки ({parsed_amount:.2f} грн) перевищує готівку на руках "
                f"({cash_on_hand:.2f} грн)."
            )
        if not details:
            details = "Готовий здати готівку адміністратору"

    if len(details) > 200:
        raise ValidationFailed("Поле реквізитів / коментаря не повинно перевищувати 200 символів.")

    if FinanceRequest.objects.filter(
        requester=courier_user,
        request_type=request_type,
        request_status=FinanceRequestStatus.PENDING,
    ).exists():
        raise ValidationFailed(
            "У вас уже є активна заявка цього типу, що очікує розгляду адміністратором."
        )

    try:
        return FinanceRequest.objects.create(
            requester=courier_user,
            courier=profile,
            request_type=request_type,
            amount=parsed_amount,
            payment_details=details,
            request_status=FinanceRequestStatus.PENDING,
        )
    except IntegrityError as exc:
        raise ValidationFailed(
            "У вас уже є активна заявка цього типу, що очікує розгляду адміністратором."
        ) from exc


@transaction.atomic
def cancel_finance_request(request_id: int, user: User):
    """Allow the requester to cancel their own pending finance request."""
    from finance.models import FinanceRequest, FinanceRequestStatus

    req = FinanceRequest.objects.select_for_update().filter(pk=request_id).first()
    if req is None:
        raise ValidationFailed("Фінансову заявку не знайдено.")
    if req.requester_id != user.pk:
        raise DomainError(
            "Недостатньо прав для скасування чужої заявки.",
            code="forbidden",
            http_status=403,
        )
    if req.request_status != FinanceRequestStatus.PENDING:
        raise ValidationFailed("Скасувати можна лише заявку у статусі «Очікує розгляду».")
    req.request_status = FinanceRequestStatus.CANCELLED
    req.processed_at = timezone.now()
    req.save(update_fields=["request_status", "processed_at"])
    return req


@transaction.atomic
def approve_finance_request(
    request_id: int,
    admin: User,
    *,
    admin_note: str = "",
):
    """Approve a pending FinanceRequest and atomically post the corresponding LedgerEntry (C7)."""
    from finance.models import FinanceRequest, FinanceRequestStatus, FinanceRequestType

    _assert_admin_user(admin)
    req = (
        FinanceRequest.objects.select_for_update(of=("self",))
        .select_related("venue", "courier")
        .filter(pk=request_id)
        .first()
    )
    if req is None:
        raise ValidationFailed("Фінансову заявку не знайдено.")
    if req.request_status != FinanceRequestStatus.PENDING:
        raise ValidationFailed("Ця фінансова заявка вже оброблена.")

    cleaned_note = (admin_note or "").strip()[:300]
    memo = cleaned_note or f"За заявкою #{req.pk} ({req.payment_details})"[:255]

    if req.request_type == FinanceRequestType.PARTNER_PAYOUT:
        assert req.venue is not None
        entry = record_partner_payout(req.venue, req.amount, admin, memo=memo)
    elif req.request_type == FinanceRequestType.COURIER_PAYOUT:
        assert req.courier is not None
        entry = record_courier_payout(req.courier, req.amount, admin, memo=memo)
    else:
        assert req.courier is not None
        entry, _payout_entry = accept_cash_with_netting(
            req.courier,
            counted=req.amount,
            retained=MONEY_ZERO,
            admin=admin,
            memo=memo,
        )

    req.request_status = FinanceRequestStatus.APPROVED
    req.ledger_entry = entry
    req.admin_note = cleaned_note
    req.processed_by = admin
    req.processed_at = timezone.now()
    req.save(
        update_fields=[
            "request_status",
            "ledger_entry",
            "admin_note",
            "processed_by",
            "processed_at",
        ]
    )
    return req


@transaction.atomic
def reject_finance_request(
    request_id: int,
    admin: User,
    *,
    admin_note: str,
):
    """Reject a pending FinanceRequest with a mandatory reason (zero LedgerEntry mutations)."""
    from finance.models import FinanceRequest, FinanceRequestStatus

    _assert_admin_user(admin)
    cleaned_note = (admin_note or "").strip()
    if not cleaned_note:
        raise ValidationFailed("Вкажіть причину відхилення фінансової заявки.")
    if len(cleaned_note) > 300:
        raise ValidationFailed("Коментар адміністратора не повинен перевищувати 300 символів.")

    req = FinanceRequest.objects.select_for_update().filter(pk=request_id).first()
    if req is None:
        raise ValidationFailed("Фінансову заявку не знайдено.")
    if req.request_status != FinanceRequestStatus.PENDING:
        raise ValidationFailed("Ця фінансова заявка вже оброблена.")

    req.request_status = FinanceRequestStatus.REJECTED
    req.admin_note = cleaned_note
    req.processed_by = admin
    req.processed_at = timezone.now()
    req.save(update_fields=["request_status", "admin_note", "processed_by", "processed_at"])
    return req
