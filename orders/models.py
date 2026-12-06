"""Cart, order snapshot, and status transition models (02_DB_SCHEMA.md §§5–6, §§9.2–9.3)."""

from __future__ import annotations

import operator
import secrets
from decimal import Decimal
from functools import reduce

from django.conf import settings
from django.db import models
from django.db.models import F, Q, Value
from django.db.models.functions import Length, Now, Round, Trim
from django.db.models.lookups import GreaterThan

from accounts.models import CourierProfile
from catalog.models import MenuItem, Modifier, Venue
from core.validators import validate_ua_phone
from orders.constants import (
    ACTIVE_COURIER_STATUSES,
    CANCEL_REASON_CODES,
    CONFIRMED_REQUIRED_STATUSES,
    COURIER_REQUIRED_STATUSES,
    FAILURE_REASON_CODES,
    FINAL_STATUSES,
    MAX_ITEM_QUANTITY,
    MIN_ITEM_QUANTITY,
    PICKUP_REQUIRED_STATUSES,
    REASON_TEXT_REQUIRED_CODES,
    VALID_TRANSITION_TUPLES,
    ActorRole,
    OrderStatus,
    PaymentMethod,
    PaymentStatus,
    ReasonCode,
    Transition,
)


def generate_delivery_pin() -> str:
    """Generate a cryptographically random 4-digit delivery confirmation PIN (1000-9999)."""
    return str(secrets.randbelow(9000) + 1000)


def _valid_transition_tuple_q() -> Q:
    """Build combined Q expression matching the 17 allowed transition tuples."""
    clauses = [
        Q(
            code=code,
            from_status=from_status,
            to_status=to_status,
            actor_role=actor_role,
        )
        for code, from_status, to_status, actor_role in VALID_TRANSITION_TUPLES
    ]
    return reduce(operator.or_, clauses)


class Cart(models.Model):
    """Server-side persistent shopping cart (one per client, single venue context)."""

    client = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="cart",
        verbose_name="Клієнт",
    )
    venue = models.ForeignKey(
        Venue,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="carts",
        verbose_name="Заклад",
    )
    updated_at = models.DateTimeField("Оновлено", auto_now=True)

    class Meta:
        verbose_name = "Кошик"
        verbose_name_plural = "Кошики"

    def __str__(self) -> str:
        venue_part = self.venue.name if self.venue_id else "порожній"
        return f"Кошик {self.client} ({venue_part})"


class CartItem(models.Model):
    """Single item configuration line inside a client's cart (no prices stored)."""

    cart = models.ForeignKey(
        Cart,
        on_delete=models.CASCADE,
        related_name="items",
        verbose_name="Кошик",
    )
    menu_item = models.ForeignKey(
        MenuItem,
        on_delete=models.CASCADE,
        related_name="cart_items",
        verbose_name="Позиція меню",
    )
    quantity = models.PositiveSmallIntegerField("Кількість", default=1)
    configuration_key = models.CharField(
        "Ключ конфігурації модифікаторів",
        max_length=255,
        blank=True,
        default="",
        help_text="Відсортовані ID модифікаторів через дефіс, наприклад '3-7-12'.",
    )
    modifiers = models.ManyToManyField(
        Modifier,
        through="CartItemModifier",
        related_name="cart_items",
        verbose_name="Модифікатори",
    )
    created_at = models.DateTimeField("Створено", auto_now_add=True)
    updated_at = models.DateTimeField("Оновлено", auto_now=True)

    class Meta:
        verbose_name = "Позиція кошика"
        verbose_name_plural = "Позиції кошика"
        ordering = ("created_at", "id")
        constraints = [
            models.CheckConstraint(
                condition=Q(
                    quantity__gte=MIN_ITEM_QUANTITY,
                    quantity__lte=MAX_ITEM_QUANTITY,
                ),
                name="orders_cartitem_quantity_range",
            ),
            models.UniqueConstraint(
                fields=["cart", "menu_item", "configuration_key"],
                name="orders_cartitem_config_unique",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.menu_item.name} × {self.quantity}"


class CartItemModifier(models.Model):
    """Selected modifier attached to a CartItem."""

    cart_item = models.ForeignKey(
        CartItem,
        on_delete=models.CASCADE,
        related_name="selected_modifiers",
        verbose_name="Позиція кошика",
    )
    modifier = models.ForeignKey(
        Modifier,
        on_delete=models.CASCADE,
        related_name="cart_item_modifiers",
        verbose_name="Модифікатор",
    )

    class Meta:
        verbose_name = "Модифікатор позиції кошика"
        verbose_name_plural = "Модифікатори позицій кошика"
        constraints = [
            models.UniqueConstraint(
                fields=["cart_item", "modifier"],
                name="orders_cartitemmod_unique",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.cart_item_id}: {self.modifier.name}"


class Order(models.Model):
    """Customer order with immutable checkout snapshots and strict DB invariants."""

    checkout_token = models.UUIDField(
        "Токен оформлення",
        editable=False,
    )
    client = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="orders",
        db_index=False,
        verbose_name="Клієнт",
    )
    venue = models.ForeignKey(
        Venue,
        on_delete=models.PROTECT,
        related_name="orders",
        db_index=False,
        verbose_name="Заклад",
    )
    courier = models.ForeignKey(
        CourierProfile,
        on_delete=models.PROTECT,
        related_name="orders",
        null=True,
        blank=True,
        db_index=False,
        verbose_name="Кур'єр",
    )
    status = models.CharField(
        "Статус",
        max_length=20,
        choices=OrderStatus.choices,
        default=OrderStatus.PENDING_PARTNER,
    )
    payment_method = models.CharField(
        "Спосіб оплати",
        max_length=8,
        choices=PaymentMethod.choices,
    )
    payment_status = models.CharField(
        "Статус оплати",
        max_length=10,
        choices=PaymentStatus.choices,
    )
    delivery_address_text = models.CharField(
        "Адреса доставки",
        max_length=255,
        blank=True,
        default="",
    )
    delivery_entrance = models.CharField(
        "Під'їзд",
        max_length=16,
        blank=True,
        default="",
    )
    delivery_floor = models.CharField(
        "Поверх",
        max_length=16,
        blank=True,
        default="",
    )
    delivery_apartment = models.CharField(
        "Квартира / офіс",
        max_length=32,
        blank=True,
        default="",
    )
    delivery_intercom = models.CharField(
        "Домофон / код воріт",
        max_length=32,
        blank=True,
        default="",
    )
    delivery_lat = models.DecimalField(
        "Широта доставки",
        max_digits=9,
        decimal_places=6,
    )
    delivery_lng = models.DecimalField(
        "Довгота доставки",
        max_digits=9,
        decimal_places=6,
    )
    contact_phone = models.CharField(
        "Контактний телефон",
        max_length=13,
        validators=[validate_ua_phone],
    )
    customer_comment = models.CharField(
        "Коментар для закладу",
        max_length=500,
        blank=True,
        default="",
    )
    courier_comment = models.CharField(
        "Коментар для кур'єра",
        max_length=300,
        blank=True,
        default="",
    )
    cash_change_from = models.DecimalField(
        "Решта з купюри (грн)",
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
    )
    estimated_prep_minutes = models.PositiveSmallIntegerField(
        "Орієнтовний час приготування (хв)",
        null=True,
        blank=True,
    )
    delivery_pin = models.CharField(
        "PIN-код вручення",
        max_length=4,
        default=generate_delivery_pin,
    )
    delivery_pin_attempts = models.PositiveSmallIntegerField(
        "Невдалих спроб введення PIN",
        default=0,
    )
    last_courier_released_at = models.DateTimeField(
        "Час останнього повернення в чергу",
        null=True,
        blank=True,
    )
    distance_km = models.DecimalField(
        "Відстань доставки (км)",
        max_digits=6,
        decimal_places=2,
    )
    items_total = models.DecimalField(
        "Сума товарів (грн)",
        max_digits=10,
        decimal_places=2,
    )
    delivery_base_fee = models.DecimalField(
        "Базова ставка доставки (грн)",
        max_digits=10,
        decimal_places=2,
    )
    delivery_fee_per_km = models.DecimalField(
        "Тариф доставки за км (грн/км)",
        max_digits=10,
        decimal_places=2,
    )
    delivery_fee = models.DecimalField(
        "Вартість доставки (грн)",
        max_digits=10,
        decimal_places=2,
    )
    # Persisted PostgreSQL generated column: total = items_total + delivery_fee.
    total = models.GeneratedField(
        expression=F("items_total") + F("delivery_fee"),
        output_field=models.DecimalField(max_digits=10, decimal_places=2),
        db_persist=True,
        verbose_name="Разом до сплати (грн)",
    )
    commission_percent = models.DecimalField(
        "Комісія платформи (%)",
        max_digits=5,
        decimal_places=2,
    )
    created_at = models.DateTimeField("Створено", db_default=Now())
    confirmed_at = models.DateTimeField("Підтверджено", null=True, blank=True)
    ready_at = models.DateTimeField("Готове до видачі", null=True, blank=True)
    courier_assigned_at = models.DateTimeField(
        "Призначено кур'єра",
        null=True,
        blank=True,
    )
    picked_up_at = models.DateTimeField("Забрано кур'єром", null=True, blank=True)
    closed_at = models.DateTimeField("Закрито", null=True, blank=True)
    closed_by_role = models.CharField(
        "Роль ініціатора закриття",
        max_length=8,
        choices=ActorRole.choices,
        null=True,
        blank=True,
    )
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="+",
        null=True,
        blank=True,
        verbose_name="Ініціатор закриття",
    )
    outcome_reason_code = models.CharField(
        "Код причини",
        max_length=32,
        choices=ReasonCode.choices,
        null=True,
        blank=True,
    )
    outcome_reason_text = models.CharField(
        "Причина / коментар",
        max_length=500,
        blank=True,
        default="",
    )
    updated_at = models.DateTimeField("Оновлено", auto_now=True)

    class Meta:
        verbose_name = "Замовлення"
        verbose_name_plural = "Замовлення"
        ordering = ("-created_at", "-id")
        constraints = [
            models.CheckConstraint(
                condition=Q(status__in=OrderStatus.values),
                name="orders_order_status_valid",
            ),
            models.CheckConstraint(
                condition=Q(payment_method__in=PaymentMethod.values),
                name="orders_order_payment_method_valid",
            ),
            # Deterministic payment_status invariant as a function of (payment_method, status).
            models.CheckConstraint(
                condition=(
                    Q(payment_method=PaymentMethod.CARD)
                    & (
                        Q(
                            status=OrderStatus.CANCELLED,
                            payment_status=PaymentStatus.REFUNDED,
                        )
                        | (
                            ~Q(status=OrderStatus.CANCELLED)
                            & Q(payment_status=PaymentStatus.PAID)
                        )
                    )
                )
                | (
                    Q(payment_method=PaymentMethod.CASH)
                    & (
                        Q(
                            status=OrderStatus.DELIVERED,
                            payment_status=PaymentStatus.PAID,
                        )
                        | Q(
                            status=OrderStatus.DELIVERY_FAILED,
                            payment_status=PaymentStatus.UNPAID,
                        )
                        | (
                            ~Q(
                                status__in=[
                                    OrderStatus.DELIVERED,
                                    OrderStatus.DELIVERY_FAILED,
                                ]
                            )
                            & Q(payment_status=PaymentStatus.PENDING)
                        )
                    )
                ),
                name="orders_order_payment_consistent",
            ),
            models.CheckConstraint(
                condition=Q(
                    items_total__gt=Decimal("0.00"),
                    delivery_fee__gte=Decimal("0.00"),
                    delivery_base_fee__gte=Decimal("0.00"),
                    delivery_fee_per_km__gte=Decimal("0.00"),
                ),
                name="orders_order_money_non_negative",
            ),
            models.CheckConstraint(
                condition=Q(distance_km__gte=Decimal("0.00")),
                name="orders_order_distance_non_negative",
            ),
            models.CheckConstraint(
                condition=Q(
                    delivery_fee=Round(
                        F("delivery_base_fee") + F("delivery_fee_per_km") * F("distance_km"),
                        2,
                    )
                ),
                name="orders_order_delivery_fee_formula",
            ),
            models.CheckConstraint(
                condition=Q(
                    commission_percent__gte=Decimal("0.00"),
                    commission_percent__lte=Decimal("100.00"),
                ),
                name="orders_order_commission_range",
            ),
            models.CheckConstraint(
                condition=Q(
                    delivery_lat__gte=Decimal("-90"),
                    delivery_lat__lte=Decimal("90"),
                    delivery_lng__gte=Decimal("-180"),
                    delivery_lng__lte=Decimal("180"),
                ),
                name="orders_order_coords_range",
            ),
            models.CheckConstraint(
                condition=Q(contact_phone__regex=r"^\+380[0-9]{9}$"),
                name="orders_order_phone_format",
            ),
            models.CheckConstraint(
                condition=Q(delivery_pin__regex=r"^[0-9]{4}$"),
                name="orders_order_pin_format",
            ),
            models.CheckConstraint(
                condition=Q(cash_change_from__isnull=True)
                | (
                    Q(payment_method=PaymentMethod.CASH)
                    & Q(cash_change_from__gt=Decimal("0.00"))
                ),
                name="orders_order_cash_change_valid",
            ),
            models.CheckConstraint(
                condition=Q(estimated_prep_minutes__isnull=True)
                | Q(estimated_prep_minutes__gte=5, estimated_prep_minutes__lte=240),
                name="orders_order_prep_minutes_range",
            ),
            models.CheckConstraint(
                condition=(
                    Q(status__in=sorted(COURIER_REQUIRED_STATUSES), courier__isnull=False)
                    | (
                        ~Q(status__in=sorted(COURIER_REQUIRED_STATUSES))
                        & Q(courier__isnull=True)
                    )
                ),
                name="orders_order_courier_by_status",
            ),
            models.CheckConstraint(
                condition=(
                    Q(courier__isnull=True, courier_assigned_at__isnull=True)
                    | Q(courier__isnull=False, courier_assigned_at__isnull=False)
                ),
                name="orders_order_assigned_at_pair",
            ),
            models.CheckConstraint(
                condition=(
                    ~Q(status__in=sorted(CONFIRMED_REQUIRED_STATUSES))
                    | Q(confirmed_at__isnull=False)
                ),
                name="orders_order_confirmed_required",
            ),
            models.CheckConstraint(
                condition=(
                    Q(ready_at__isnull=True)
                    | (Q(confirmed_at__isnull=False) & Q(ready_at__gte=F("confirmed_at")))
                ),
                name="orders_order_ready_after_confirm",
            ),
            models.CheckConstraint(
                condition=(
                    ~Q(status__in=sorted(PICKUP_REQUIRED_STATUSES))
                    | Q(picked_up_at__isnull=False, ready_at__isnull=False)
                ),
                name="orders_order_pickup_requires_ready",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        status__in=sorted(FINAL_STATUSES),
                        closed_at__isnull=False,
                        closed_by_role__isnull=False,
                    )
                    | (
                        ~Q(status__in=sorted(FINAL_STATUSES))
                        & Q(closed_at__isnull=True, closed_by_role__isnull=True)
                    )
                ),
                name="orders_order_closed_consistent",
            ),
            models.CheckConstraint(
                condition=(
                    Q(closed_by_role__isnull=True, closed_by__isnull=True)
                    | Q(closed_by_role=ActorRole.SYSTEM, closed_by__isnull=True)
                    | (~Q(closed_by_role=ActorRole.SYSTEM) & Q(closed_by__isnull=False))
                ),
                name="orders_order_system_actor",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        status__in=[OrderStatus.CANCELLED, OrderStatus.DELIVERY_FAILED],
                        outcome_reason_code__isnull=False,
                    )
                    | (
                        ~Q(status__in=[OrderStatus.CANCELLED, OrderStatus.DELIVERY_FAILED])
                        & Q(outcome_reason_code__isnull=True)
                    )
                ),
                name="orders_order_outcome_reason",
            ),
            models.CheckConstraint(
                condition=(
                    ~Q(status=OrderStatus.DELIVERY_FAILED)
                    | Q(outcome_reason_code__in=sorted(FAILURE_REASON_CODES))
                ),
                name="orders_order_failure_reason_valid",
            ),
            models.CheckConstraint(
                condition=(
                    ~Q(status=OrderStatus.CANCELLED)
                    | Q(outcome_reason_code__in=sorted(CANCEL_REASON_CODES))
                ),
                name="orders_order_cancel_reason_valid",
            ),
            models.CheckConstraint(
                condition=(
                    Q(outcome_reason_code__isnull=True)
                    | ~Q(outcome_reason_code__in=sorted(REASON_TEXT_REQUIRED_CODES))
                    | Q(GreaterThan(Length(Trim(F("outcome_reason_text"))), Value(0)))
                ),
                name="orders_order_reason_text_required",
            ),
            models.UniqueConstraint(
                fields=["checkout_token"],
                name="orders_order_checkout_token_unique",
            ),
            # Critical concurrency invariant: at most 1 active order per courier.
            models.UniqueConstraint(
                fields=["courier"],
                condition=Q(status__in=sorted(ACTIVE_COURIER_STATUSES)),
                name="orders_order_one_active_per_courier",
                violation_error_message="Кур'єр уже має активне замовлення.",
            ),
        ]
        indexes = [
            models.Index(
                fields=["confirmed_at"],
                condition=Q(status=OrderStatus.PROCESSING, courier__isnull=True),
                name="orders_order_queue_idx",
            ),
            models.Index(
                fields=["created_at"],
                condition=Q(status=OrderStatus.PENDING_PARTNER),
                name="orders_order_pending_idx",
            ),
            models.Index(
                fields=["venue", "status", "-created_at"],
                name="orders_order_venue_status_idx",
            ),
            models.Index(
                fields=["client", "-created_at"],
                name="orders_ord_client_created_idx",
            ),
            models.Index(
                fields=["courier", "-closed_at"],
                name="orders_ord_courier_closed_idx",
            ),
            models.Index(
                fields=["status", "-created_at"],
                name="orders_ord_status_created_idx",
            ),
            models.Index(
                fields=["-created_at"],
                name="orders_order_created_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"Замовлення #{self.pk} ({self.get_status_display()})"

    @property
    def pickup_code(self) -> str:
        """Short visual handoff code shared between venue and assigned courier (T11)."""
        suffix = self.checkout_token.hex[:4].upper() if self.checkout_token else "0000"
        return f"#{self.pk}-{suffix}"

    @property
    def formatted_delivery_details(self) -> str:
        """Human-readable structured address details (entrance, floor, apartment, intercom)."""
        parts: list[str] = []
        if self.delivery_entrance:
            parts.append(f"під'їзд {self.delivery_entrance}")
        if self.delivery_floor:
            parts.append(f"поверх {self.delivery_floor}")
        if self.delivery_apartment:
            parts.append(f"кв./офіс {self.delivery_apartment}")
        if self.delivery_intercom:
            parts.append(f"домофон {self.delivery_intercom}")
        return ", ".join(parts)


class OrderItem(models.Model):
    """Immutable snapshot of an ordered menu item at checkout time."""

    order = models.ForeignKey(
        Order,
        on_delete=models.CASCADE,
        related_name="items",
        verbose_name="Замовлення",
    )
    menu_item = models.ForeignKey(
        MenuItem,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="order_items",
        verbose_name="Позиція меню (довідково)",
    )
    item_name = models.CharField("Назва позиції", max_length=150)
    base_price = models.DecimalField(
        "Базова ціна (грн)",
        max_digits=10,
        decimal_places=2,
    )
    modifiers_price = models.DecimalField(
        "Надбавка модифікаторів (грн)",
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
    )
    unit_price = models.GeneratedField(
        expression=F("base_price") + F("modifiers_price"),
        output_field=models.DecimalField(max_digits=10, decimal_places=2),
        db_persist=True,
        verbose_name="Ціна за одиницю (грн)",
    )
    quantity = models.PositiveSmallIntegerField("Кількість")
    # PostgreSQL does not allow a generated column to reference another generated column,
    # so the full expression is written explicitly.
    line_total = models.GeneratedField(
        expression=(F("base_price") + F("modifiers_price")) * F("quantity"),
        output_field=models.DecimalField(max_digits=10, decimal_places=2),
        db_persist=True,
        verbose_name="Сума позиції (грн)",
    )

    class Meta:
        verbose_name = "Позиція замовлення"
        verbose_name_plural = "Позиції замовлення"
        ordering = ("id",)
        constraints = [
            models.CheckConstraint(
                condition=Q(
                    base_price__gte=Decimal("0.00"),
                    modifiers_price__gte=Decimal("0.00"),
                ),
                name="orders_orderitem_prices_non_negative",
            ),
            models.CheckConstraint(
                condition=Q(
                    quantity__gte=MIN_ITEM_QUANTITY,
                    quantity__lte=MAX_ITEM_QUANTITY,
                ),
                name="orders_orderitem_quantity_range",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.item_name} × {self.quantity}"


class OrderItemModifier(models.Model):
    """Immutable snapshot of a selected modifier on an OrderItem."""

    order_item = models.ForeignKey(
        OrderItem,
        on_delete=models.CASCADE,
        related_name="modifiers",
        verbose_name="Позиція замовлення",
    )
    modifier = models.ForeignKey(
        Modifier,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="order_item_modifiers",
        verbose_name="Модифікатор (довідково)",
    )
    group_name = models.CharField("Назва групи", max_length=100)
    modifier_name = models.CharField("Назва модифікатора", max_length=100)
    price_delta = models.DecimalField(
        "Надбавка (грн)",
        max_digits=10,
        decimal_places=2,
    )

    class Meta:
        verbose_name = "Модифікатор позиції замовлення"
        verbose_name_plural = "Модифікатори позицій замовлення"
        ordering = ("id",)
        constraints = [
            models.CheckConstraint(
                condition=Q(price_delta__gte=Decimal("0.00")),
                name="orders_orderitemmod_delta_non_negative",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.group_name}: {self.modifier_name}"


class OrderStatusTransition(models.Model):
    """Append-only audit log of every order FSM status transition (Table 4.1 TZ)."""

    order = models.ForeignKey(
        Order,
        on_delete=models.PROTECT,
        related_name="transitions",
        db_index=False,
        verbose_name="Замовлення",
    )
    code = models.PositiveSmallIntegerField(
        "Код переходу",
        choices=Transition.choices,
    )
    from_status = models.CharField(
        "Зі статусу",
        max_length=20,
        choices=OrderStatus.choices,
    )
    to_status = models.CharField(
        "У статус",
        max_length=20,
        choices=OrderStatus.choices,
    )
    actor_role = models.CharField(
        "Роль ініціатора",
        max_length=8,
        choices=ActorRole.choices,
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="+",
        null=True,
        blank=True,
        verbose_name="Ініціатор",
    )
    courier = models.ForeignKey(
        CourierProfile,
        on_delete=models.PROTECT,
        related_name="+",
        null=True,
        blank=True,
        verbose_name="Кур'єр",
    )
    reason_code = models.CharField(
        "Код причини",
        max_length=32,
        choices=ReasonCode.choices,
        null=True,
        blank=True,
    )
    reason_text = models.CharField(
        "Причина / коментар",
        max_length=500,
        blank=True,
        default="",
    )
    created_at = models.DateTimeField("Час переходу", db_default=Now())

    class Meta:
        verbose_name = "Перехід статусу замовлення"
        verbose_name_plural = "Журнал переходів статусів"
        ordering = ("created_at", "id")
        constraints = [
            models.CheckConstraint(
                condition=Q(code__gte=1, code__lte=15),
                name="orders_transition_code_range",
            ),
            models.CheckConstraint(
                condition=_valid_transition_tuple_q(),
                name="orders_transition_valid_tuple",
            ),
            models.CheckConstraint(
                condition=(
                    Q(actor_role=ActorRole.SYSTEM, actor__isnull=True)
                    | (~Q(actor_role=ActorRole.SYSTEM) & Q(actor__isnull=False))
                ),
                name="orders_transition_system_actor",
            ),
            models.CheckConstraint(
                condition=(
                    ~Q(
                        code__in=[
                            Transition.COURIER_ACCEPT,
                            Transition.COURIER_RELEASE,
                            Transition.COURIER_PICKUP,
                            Transition.COURIER_DELIVER,
                            Transition.COURIER_DELIVERY_FAILED,
                        ]
                    )
                    | Q(courier__isnull=False)
                ),
                name="orders_transition_courier_present",
            ),
        ]
        indexes = [
            models.Index(
                fields=["order", "created_at"],
                name="orders_transition_order_idx",
            ),
            models.Index(
                fields=["created_at"],
                name="orders_transition_created_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"Замовлення #{self.order_id}: T{self.code} ({self.from_status} -> {self.to_status})"


class OrderFeedback(models.Model):
    """Lightweight post-delivery quality confirmation in a separate table (G3).

    Kept separate from `orders_order` so the PostgreSQL `orders_order_guard()` final-status
    freeze trigger remains completely intact.
    """

    order = models.OneToOneField(
        Order,
        on_delete=models.PROTECT,
        related_name="feedback",
        verbose_name="Замовлення",
    )
    client = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="order_feedbacks",
        verbose_name="Клієнт",
    )
    is_satisfied = models.BooleanField("Замовленням задоволений")
    comment = models.CharField("Коментар", max_length=500, blank=True, default="")
    created_at = models.DateTimeField("Дата оцінки", auto_now_add=True)

    class Meta:
        verbose_name = "Відгук якості доставки"
        verbose_name_plural = "Відгуки якості доставки"
        ordering = ("-created_at", "-id")

    def __str__(self) -> str:
        verdict = "Все добре" if self.is_satisfied else "Є проблема"
        return f"Оцінка замовлення #{self.order_id}: {verdict}"


class VenueReview(models.Model):
    """Client star rating (1–5) and optional review for a venue after order delivery.

    Stored in a separate table linked 1-to-1 with `Order` so the PostgreSQL
    `orders_order_guard()` final-status freeze trigger stays untouched and each
    delivered order can produce at most one venue review.
    """

    order = models.OneToOneField(
        Order,
        on_delete=models.PROTECT,
        related_name="venue_review",
        verbose_name="Замовлення",
    )
    venue = models.ForeignKey(
        Venue,
        on_delete=models.PROTECT,
        related_name="reviews",
        db_index=False,
        verbose_name="Заклад",
    )
    client = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="venue_reviews",
        verbose_name="Клієнт",
    )
    rating = models.PositiveSmallIntegerField("Оцінка закладу (1–5)")
    comment = models.CharField(
        "Відгук про заклад",
        max_length=1000,
        blank=True,
        default="",
    )
    is_visible = models.BooleanField("Відображати публічно", default=True)
    created_at = models.DateTimeField("Дата відгуку", db_default=Now())
    updated_at = models.DateTimeField("Оновлено", auto_now=True)

    class Meta:
        verbose_name = "Відгук про заклад"
        verbose_name_plural = "Відгуки про заклади"
        ordering = ("-created_at", "-id")
        constraints = [
            models.CheckConstraint(
                condition=Q(rating__gte=1, rating__lte=5),
                name="orders_venuereview_rating_range",
            ),
        ]
        indexes = [
            models.Index(
                fields=["venue", "is_visible", "-created_at"],
                name="orders_venuereview_vis_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"Відгук про «{self.venue.name}» ({self.rating}/5, замовлення #{self.order_id})"


class CourierReview(models.Model):
    """Client star rating (1–5) and optional review for a courier after order delivery.

    Stored in a separate table linked 1-to-1 with `Order` to preserve order immutability
    and prevent duplicate reviews for the same delivery.
    """

    order = models.OneToOneField(
        Order,
        on_delete=models.PROTECT,
        related_name="courier_review",
        verbose_name="Замовлення",
    )
    courier = models.ForeignKey(
        CourierProfile,
        on_delete=models.PROTECT,
        related_name="reviews",
        db_index=False,
        verbose_name="Кур'єр",
    )
    client = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="courier_reviews",
        verbose_name="Клієнт",
    )
    rating = models.PositiveSmallIntegerField("Оцінка кур'єра (1–5)")
    comment = models.CharField(
        "Відгук про кур'єра",
        max_length=1000,
        blank=True,
        default="",
    )
    is_visible = models.BooleanField("Відображати публічно", default=True)
    created_at = models.DateTimeField("Дата відгуку", db_default=Now())
    updated_at = models.DateTimeField("Оновлено", auto_now=True)

    class Meta:
        verbose_name = "Відгук про кур'єра"
        verbose_name_plural = "Відгуки про кур'єрів"
        ordering = ("-created_at", "-id")
        constraints = [
            models.CheckConstraint(
                condition=Q(rating__gte=1, rating__lte=5),
                name="orders_courierreview_rating_range",
            ),
        ]
        indexes = [
            models.Index(
                fields=["courier", "is_visible", "-created_at"],
                name="orders_courierreview_vis_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"Відгук про кур'єра {self.courier.user.full_name} ({self.rating}/5, замовлення #{self.order_id})"
