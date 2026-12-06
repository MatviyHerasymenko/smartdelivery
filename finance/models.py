"""Financial models: OrderSettlement, immutable LedgerEntry, and ClientDebt.

Implements docs/02_DB_SCHEMA.md §7, §9.3, and §10.4 strictly:
- `OrderSettlement`: self-contained append-only settlement document created once
  per finalized order (T13/T14), enforcing exact commission/partner/courier/cash
  formulas via PostgreSQL CHECK constraints.
- `LedgerEntry`: append-only signed ledger for venues and couriers with
  multi-layered immutability (ORM save/delete + LedgerQuerySet + DB triggers),
  type-dependent sign/party/order CHECK constraints, covering index for courier
  cash-on-hand index-only scans, and partial unique index preventing duplicate
  order accruals.
- `ClientDebt`: cash delivery failure debt (T14 cash) with strict open/paid/
  written_off state consistency CHECK constraints and DB freeze trigger once closed.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import F, Q, Value
from django.db.models.functions import Length, Now, Round, Trim
from django.db.models.lookups import GreaterThan

from accounts.models import CourierProfile
from catalog.models import Venue
from core.exceptions import ImmutableRecordError
from core.money import MONEY_ZERO
from orders.constants import PaymentMethod
from orders.models import Order


class SettlementOutcome(models.TextChoices):
    """Final order outcomes that generate a financial settlement (T13 / T14)."""

    DELIVERED = "delivered", "Доставлено"
    DELIVERY_FAILED = "delivery_failed", "Не вдалось доставити"


class LedgerEntryType(models.TextChoices):
    """All 6 allowed ledger entry types (03_FSM_AND_FINANCE.md §6.2)."""

    PARTNER_ACCRUAL = "partner_accrual", "Нарахування партнеру"
    PARTNER_PAYOUT = "partner_payout", "Виплата партнеру"
    COURIER_EARNING = "courier_earning", "Винагорода кур'єру"
    COURIER_CASH_COLLECTED = "courier_cash_collected", "Отримано готівку від клієнта"
    COURIER_CASH_HANDOVER = "courier_cash_handover", "Здача готівки адміністратору"
    COURIER_PAYOUT = "courier_payout", "Виплата кур'єру"


# Partitioning of LedgerEntryType by account party, original sign, order linkage, and cash flow.
PARTNER_ENTRY_TYPES: tuple[str, ...] = (
    LedgerEntryType.PARTNER_ACCRUAL,
    LedgerEntryType.PARTNER_PAYOUT,
)
COURIER_ENTRY_TYPES: tuple[str, ...] = (
    LedgerEntryType.COURIER_EARNING,
    LedgerEntryType.COURIER_CASH_COLLECTED,
    LedgerEntryType.COURIER_CASH_HANDOVER,
    LedgerEntryType.COURIER_PAYOUT,
)
POSITIVE_ENTRY_TYPES: tuple[str, ...] = (
    LedgerEntryType.PARTNER_ACCRUAL,
    LedgerEntryType.COURIER_EARNING,
    LedgerEntryType.COURIER_CASH_HANDOVER,
)
NEGATIVE_ENTRY_TYPES: tuple[str, ...] = (
    LedgerEntryType.PARTNER_PAYOUT,
    LedgerEntryType.COURIER_CASH_COLLECTED,
    LedgerEntryType.COURIER_PAYOUT,
)
ORDER_LINKED_ENTRY_TYPES: tuple[str, ...] = (
    LedgerEntryType.PARTNER_ACCRUAL,
    LedgerEntryType.COURIER_EARNING,
    LedgerEntryType.COURIER_CASH_COLLECTED,
)
NON_ORDER_ENTRY_TYPES: tuple[str, ...] = (
    LedgerEntryType.PARTNER_PAYOUT,
    LedgerEntryType.COURIER_CASH_HANDOVER,
    LedgerEntryType.COURIER_PAYOUT,
)
CASH_ENTRY_TYPES: tuple[str, ...] = (
    LedgerEntryType.COURIER_CASH_COLLECTED,
    LedgerEntryType.COURIER_CASH_HANDOVER,
)


class DebtStatus(models.TextChoices):
    """Lifecycle states of a client debt record (02_DB_SCHEMA.md §7.3)."""

    OPEN = "open", "Відкрита"
    PAID = "paid", "Погашена"
    WRITTEN_OFF = "written_off", "Списана"


class DebtCloseMethod(models.TextChoices):
    """Ways an open client debt can be closed."""

    CLIENT_CARD_DEMO = "client_card_demo", "Оплата карткою клієнтом (демо)"
    ADMIN_MANUAL = "admin_manual", "Ручне погашення адміністратором"
    ADMIN_WRITE_OFF = "admin_write_off", "Списання адміністратором"


class LedgerQuerySet(models.QuerySet):
    """Append-only QuerySet forbidding bulk UPDATE and DELETE at the ORM layer.

    Used by both `LedgerEntry` and `OrderSettlement` as part of defense-in-depth
    immutability (02_DB_SCHEMA.md §10.4) alongside PostgreSQL triggers.
    """

    def update(self, **kwargs):
        raise ImmutableRecordError(
            "Фінансові записи є незмінними: оновлення через QuerySet.update() заборонено."
        )

    def delete(self):
        raise ImmutableRecordError(
            "Фінансові записи є незмінними: видалення через QuerySet.delete() заборонено."
        )


class LedgerManager(models.Manager.from_queryset(LedgerQuerySet)):
    """Manager exposing append-only LedgerQuerySet and blocking bulk_update."""

    def bulk_update(self, objs, fields, batch_size=None):
        raise ImmutableRecordError(
            "Фінансові записи є незмінними: bulk_update() заборонено."
        )


class OrderSettlement(models.Model):
    """Immutable financial settlement document created once per T13/T14 order.

    All monetary components are stored explicitly and validated by PostgreSQL
    CHECK constraints so zero-remainder distribution holds structurally:
        partner_amount + courier_amount + commission_amount == items_total + delivery_fee
    """

    order = models.OneToOneField(
        Order,
        on_delete=models.PROTECT,
        related_name="settlement",
        verbose_name="Замовлення",
    )
    outcome = models.CharField(
        "Результат доставки",
        max_length=16,
        choices=SettlementOutcome.choices,
    )
    payment_method = models.CharField(
        "Спосіб оплати",
        max_length=8,
        choices=PaymentMethod.choices,
    )
    items_total = models.DecimalField(
        "Сума товарів (грн)",
        max_digits=10,
        decimal_places=2,
    )
    delivery_fee = models.DecimalField(
        "Вартість доставки (грн)",
        max_digits=10,
        decimal_places=2,
    )
    commission_percent = models.DecimalField(
        "Комісія платформи (%)",
        max_digits=5,
        decimal_places=2,
    )
    commission_amount = models.DecimalField(
        "Сума комісії (грн)",
        max_digits=10,
        decimal_places=2,
    )
    partner_amount = models.DecimalField(
        "Нарахування партнеру (грн)",
        max_digits=10,
        decimal_places=2,
    )
    courier_amount = models.DecimalField(
        "Винагорода кур'єру (грн)",
        max_digits=10,
        decimal_places=2,
    )
    cash_collected = models.DecimalField(
        "Отримано готівки кур'єром (грн)",
        max_digits=10,
        decimal_places=2,
        default=MONEY_ZERO,
    )
    created_at = models.DateTimeField("Створено", db_default=Now())

    objects = LedgerManager()

    class Meta:
        verbose_name = "Фінансовий запис замовлення"
        verbose_name_plural = "Фінансові записи замовлень"
        ordering = ("-created_at", "-id")
        constraints = [
            models.CheckConstraint(
                condition=Q(outcome__in=SettlementOutcome.values),
                name="finance_settlement_outcome_valid",
            ),
            models.CheckConstraint(
                condition=Q(payment_method__in=PaymentMethod.values),
                name="finance_settlement_payment_valid",
            ),
            models.CheckConstraint(
                condition=Q(
                    items_total__gte=Decimal("0.00"),
                    delivery_fee__gte=Decimal("0.00"),
                    commission_percent__gte=Decimal("0.00"),
                    commission_percent__lte=Decimal("100.00"),
                    commission_amount__gte=Decimal("0.00"),
                    partner_amount__gte=Decimal("0.00"),
                    courier_amount__gte=Decimal("0.00"),
                    cash_collected__gte=Decimal("0.00"),
                ),
                name="finance_settlement_non_negative",
            ),
            # PostgreSQL ROUND(numeric, 2) rounds half away from zero, matching
            # Python's ROUND_HALF_UP for non-negative values (03_FSM §7.2).
            models.CheckConstraint(
                condition=Q(
                    commission_amount=Round(
                        F("items_total") * F("commission_percent") / Value(Decimal("100")),
                        2,
                    )
                ),
                name="finance_settlement_commission_formula",
            ),
            models.CheckConstraint(
                condition=Q(partner_amount=F("items_total") - F("commission_amount")),
                name="finance_settlement_partner_formula",
            ),
            models.CheckConstraint(
                condition=Q(courier_amount=F("delivery_fee")),
                name="finance_settlement_courier_formula",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        payment_method=PaymentMethod.CASH,
                        outcome=SettlementOutcome.DELIVERED,
                        cash_collected=F("items_total") + F("delivery_fee"),
                    )
                    | (
                        ~Q(
                            payment_method=PaymentMethod.CASH,
                            outcome=SettlementOutcome.DELIVERED,
                        )
                        & Q(cash_collected=Decimal("0.00"))
                    )
                ),
                name="finance_settlement_cash_formula",
            ),
        ]
        indexes = [
            models.Index(
                fields=["created_at"],
                name="finance_settlement_created_idx",
            ),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding or self.pk is not None or kwargs.get("force_update"):
            raise ImmutableRecordError(
                "Фінансовий запис замовлення є незмінним і не може бути відредагований."
            )
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ImmutableRecordError(
            "Фінансовий запис замовлення є незмінним і не може бути видалений."
        )

    def __str__(self) -> str:
        return f"Фінансовий запис замовлення №{self.order_id} ({self.get_outcome_display()})"


class LedgerEntry(models.Model):
    """Immutable signed accounting journal entry for partner and courier accounts.

    Account balance is always derived as SUM(amount); courier cash on hand is
    derived as -SUM(amount) over cash entry types. Corrections are performed
    exclusively by appending a mirror reversal entry (`reversal_of`).
    """

    operation_id = models.UUIDField(
        "Ідентифікатор операції",
        default=uuid.uuid4,
        editable=False,
    )
    entry_type = models.CharField(
        "Тип проводки",
        max_length=32,
        choices=LedgerEntryType.choices,
    )
    venue = models.ForeignKey(
        Venue,
        on_delete=models.PROTECT,
        related_name="ledger_entries",
        null=True,
        blank=True,
        db_index=False,
        verbose_name="Заклад",
    )
    courier = models.ForeignKey(
        CourierProfile,
        on_delete=models.PROTECT,
        related_name="ledger_entries",
        null=True,
        blank=True,
        db_index=False,
        verbose_name="Кур'єр",
    )
    amount = models.DecimalField(
        "Сума (грн)",
        max_digits=10,
        decimal_places=2,
    )
    order = models.ForeignKey(
        Order,
        on_delete=models.PROTECT,
        related_name="ledger_entries",
        null=True,
        blank=True,
        verbose_name="Замовлення",
    )
    reversal_of = models.OneToOneField(
        "self",
        on_delete=models.PROTECT,
        related_name="reversed_by",
        null=True,
        blank=True,
        verbose_name="Сторно проводки",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="+",
        null=True,
        blank=True,
        verbose_name="Ініціатор",
    )
    memo = models.CharField(
        "Коментар / причина",
        max_length=500,
        blank=True,
        default="",
    )
    created_at = models.DateTimeField("Створено", db_default=Now())

    objects = LedgerManager()

    class Meta:
        verbose_name = "Фінансова проводка"
        verbose_name_plural = "Журнал фінансових проводок"
        ordering = ("-created_at", "-id")
        constraints = [
            models.CheckConstraint(
                condition=Q(entry_type__in=LedgerEntryType.values),
                name="finance_ledger_type_valid",
            ),
            # Partner entries target venue only; courier entries target courier only.
            models.CheckConstraint(
                condition=(
                    Q(
                        entry_type__in=PARTNER_ENTRY_TYPES,
                        venue__isnull=False,
                        courier__isnull=True,
                    )
                    | Q(
                        entry_type__in=COURIER_ENTRY_TYPES,
                        courier__isnull=False,
                        venue__isnull=True,
                    )
                ),
                name="finance_ledger_party_by_type",
            ),
            models.CheckConstraint(
                condition=~Q(amount=Decimal("0.00")),
                name="finance_ledger_amount_nonzero",
            ),
            # Original entries follow canonical sign by type; reversals invert the sign.
            models.CheckConstraint(
                condition=(
                    Q(reversal_of__isnull=True)
                    & (
                        Q(
                            entry_type__in=POSITIVE_ENTRY_TYPES,
                            amount__gt=Decimal("0.00"),
                        )
                        | Q(
                            entry_type__in=NEGATIVE_ENTRY_TYPES,
                            amount__lt=Decimal("0.00"),
                        )
                    )
                )
                | (
                    Q(reversal_of__isnull=False)
                    & (
                        Q(
                            entry_type__in=POSITIVE_ENTRY_TYPES,
                            amount__lt=Decimal("0.00"),
                        )
                        | Q(
                            entry_type__in=NEGATIVE_ENTRY_TYPES,
                            amount__gt=Decimal("0.00"),
                        )
                    )
                ),
                name="finance_ledger_sign_by_type",
            ),
            # Order-based entries require order_id; payouts and cash handovers forbid it.
            models.CheckConstraint(
                condition=(
                    Q(entry_type__in=ORDER_LINKED_ENTRY_TYPES, order__isnull=False)
                    | Q(entry_type__in=NON_ORDER_ENTRY_TYPES, order__isnull=True)
                ),
                name="finance_ledger_order_link",
            ),
            # Reversals must carry an actor and non-blank reason text.
            models.CheckConstraint(
                condition=Q(reversal_of__isnull=True)
                | (
                    Q(created_by__isnull=False)
                    & GreaterThan(Length(Trim(F("memo"))), Value(0))
                ),
                name="finance_ledger_reversal_meta",
            ),
            models.CheckConstraint(
                condition=Q(reversal_of__isnull=True) | ~Q(reversal_of=F("id")),
                name="finance_ledger_not_self_reversal",
            ),
            # Partial unique constraint: each order can have at most one non-reversal
            # entry of each type, making duplicate order settlement structurally impossible.
            models.UniqueConstraint(
                fields=["order", "entry_type"],
                condition=Q(reversal_of__isnull=True, order__isnull=False),
                name="finance_ledger_order_type_unique",
            ),
        ]
        indexes = [
            models.Index(
                fields=["venue", "created_at"],
                condition=Q(venue__isnull=False),
                name="finance_ledger_venue_idx",
            ),
            models.Index(
                fields=["courier", "created_at"],
                condition=Q(courier__isnull=False),
                name="finance_ledger_courier_idx",
            ),
            # Covering index for courier balance & cash-on-hand index-only scans.
            models.Index(
                fields=["courier", "entry_type"],
                include=["amount"],
                condition=Q(courier__isnull=False),
                name="finance_ledger_courier_cover_idx",
            ),
            models.Index(
                fields=["entry_type", "created_at"],
                name="finance_ledger_type_created_idx",
            ),
            models.Index(
                fields=["created_at"],
                name="finance_ledger_created_idx",
            ),
            models.Index(
                fields=["operation_id"],
                name="finance_ledger_operation_idx",
            ),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding or self.pk is not None or kwargs.get("force_update"):
            raise ImmutableRecordError(
                "Фінансова проводка є незмінною. Для виправлення створіть сторно."
            )
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ImmutableRecordError(
            "Фінансова проводка є незмінною і не може бути видалена."
        )

    @property
    def is_reversal(self) -> bool:
        return self.reversal_of_id is not None

    def __str__(self) -> str:
        prefix = "СТОРНО " if self.reversal_of_id else ""
        return f"{prefix}{self.get_entry_type_display()}: {self.amount:+.2f} грн"


class ClientDebt(models.Model):
    """Client debt opened on failed cash delivery (T14 cash, 02_DB_SCHEMA.md §7.3).

    While any debt row has `status='open'`, checkout of new orders is blocked.
    Once closed (`paid` or `written_off`), the row is frozen by `finance_debt_guard`.
    """

    client = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="debts",
        db_index=False,
        verbose_name="Клієнт",
    )
    order = models.OneToOneField(
        Order,
        on_delete=models.PROTECT,
        related_name="debt",
        verbose_name="Замовлення",
    )
    amount = models.DecimalField(
        "Сума боргу (грн)",
        max_digits=10,
        decimal_places=2,
    )
    status = models.CharField(
        "Статус",
        max_length=12,
        choices=DebtStatus.choices,
        default=DebtStatus.OPEN,
    )
    created_at = models.DateTimeField("Створено", db_default=Now())
    closed_at = models.DateTimeField("Закрито", null=True, blank=True)
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="+",
        null=True,
        blank=True,
        verbose_name="Хто закрив",
    )
    close_method = models.CharField(
        "Спосіб закриття",
        max_length=16,
        choices=DebtCloseMethod.choices,
        null=True,
        blank=True,
    )
    close_reason = models.CharField(
        "Причина / примітка",
        max_length=500,
        blank=True,
        default="",
    )

    class Meta:
        verbose_name = "Заборгованість клієнта"
        verbose_name_plural = "Заборгованості клієнтів"
        ordering = ("-created_at", "-id")
        constraints = [
            models.CheckConstraint(
                condition=Q(amount__gt=Decimal("0.00")),
                name="finance_debt_amount_positive",
            ),
            models.CheckConstraint(
                condition=Q(status__in=DebtStatus.values),
                name="finance_debt_status_valid",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        status=DebtStatus.OPEN,
                        closed_at__isnull=True,
                        close_method__isnull=True,
                        closed_by__isnull=True,
                    )
                    | Q(
                        status=DebtStatus.PAID,
                        closed_at__isnull=False,
                        closed_by__isnull=False,
                        close_method__in=[
                            DebtCloseMethod.CLIENT_CARD_DEMO,
                            DebtCloseMethod.ADMIN_MANUAL,
                        ],
                    )
                    | (
                        Q(
                            status=DebtStatus.WRITTEN_OFF,
                            closed_at__isnull=False,
                            closed_by__isnull=False,
                            close_method=DebtCloseMethod.ADMIN_WRITE_OFF,
                        )
                        & GreaterThan(Length(Trim(F("close_reason"))), Value(0))
                    )
                ),
                name="finance_debt_state_consistent",
            ),
        ]
        indexes = [
            models.Index(
                fields=["client"],
                condition=Q(status=DebtStatus.OPEN),
                name="finance_debt_open_client_idx",
            ),
            models.Index(
                fields=["status", "closed_at"],
                name="finance_debt_status_closed_idx",
            ),
            models.Index(
                fields=["client", "-created_at"],
                name="finance_debt_client_idx",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"Борг #{self.pk} (замовлення №{self.order_id}): "
            f"{self.amount:.2f} грн — {self.get_status_display()}"
        )


class FinanceRequestType(models.TextChoices):
    """Types of participant-initiated financial requests (C7)."""

    PARTNER_PAYOUT = "partner_payout", "Запит на виплату партнеру"
    COURIER_PAYOUT = "courier_payout", "Запит на виплату кур'єру"
    CASH_HANDOVER = "cash_handover", "Запит на здачу готівки кур'єром"


class FinanceRequestStatus(models.TextChoices):
    """Lifecycle states of a FinanceRequest (named `request_status` for AST safety)."""

    PENDING = "pending", "Очікує розгляду"
    APPROVED = "approved", "Виконано"
    REJECTED = "rejected", "Відхилено"
    CANCELLED = "cancelled", "Скасовано учасником"


class FinanceRequest(models.Model):
    """Two-way initiation of partner payouts & courier cash handovers/payouts (C7).

    Creating or rejecting a FinanceRequest NEVER mutates `LedgerEntry`.
    Ledger entries are created strictly when an administrator approves the request
    via `finance.services.approve_finance_request()`.
    """

    RequestType = FinanceRequestType
    RequestStatus = FinanceRequestStatus

    requester = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="finance_requests",
        verbose_name="Ініціатор заявки",
    )
    venue = models.ForeignKey(
        Venue,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="finance_requests",
        verbose_name="Заклад",
    )
    courier = models.ForeignKey(
        CourierProfile,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="finance_requests",
        verbose_name="Кур'єр",
    )
    request_type = models.CharField(
        "Тип заявки",
        max_length=24,
        choices=FinanceRequestType.choices,
    )
    amount = models.DecimalField(
        "Сума (грн)",
        max_digits=10,
        decimal_places=2,
    )
    payment_details = models.CharField(
        "Реквізити / коментар",
        max_length=200,
        blank=True,
        default="",
    )
    request_status = models.CharField(
        "Статус заявки",
        max_length=16,
        choices=FinanceRequestStatus.choices,
        default=FinanceRequestStatus.PENDING,
    )
    ledger_entry = models.OneToOneField(
        LedgerEntry,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="finance_request",
        verbose_name="Проводка в журналі",
    )
    admin_note = models.CharField(
        "Коментар адміністратора",
        max_length=300,
        blank=True,
        default="",
    )
    processed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="processed_finance_requests",
        verbose_name="Обробив адміністратор",
    )
    created_at = models.DateTimeField("Створено", auto_now_add=True)
    processed_at = models.DateTimeField("Оброблено", null=True, blank=True)

    class Meta:
        verbose_name = "Фінансова заявка"
        verbose_name_plural = "Фінансові заявки (виплати / готівка)"
        ordering = ("-created_at", "-id")
        constraints = [
            models.CheckConstraint(
                condition=Q(amount__gt=Decimal("0.00")),
                name="finance_request_amount_positive",
            ),
            models.CheckConstraint(
                condition=Q(request_type__in=FinanceRequestType.values),
                name="finance_request_type_valid",
            ),
            models.CheckConstraint(
                condition=Q(request_status__in=FinanceRequestStatus.values),
                name="finance_request_status_valid",
            ),
            models.UniqueConstraint(
                fields=["requester", "request_type"],
                condition=Q(request_status=FinanceRequestStatus.PENDING),
                name="finance_request_one_pending_per_type",
                violation_error_message="У вас уже є активна заявка цього типу, що очікує розгляду.",
            ),
        ]
        indexes = [
            models.Index(
                fields=["request_status", "-created_at"],
                name="finance_req_status_created_idx",
            ),
            models.Index(
                fields=["requester", "-created_at"],
                name="finance_req_requester_idx",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"Заявка #{self.pk}: {self.get_request_type_display()} — "
            f"{self.amount:.2f} грн ({self.get_request_status_display()})"
        )
