"""Core domain models: singleton PlatformSettings."""

from __future__ import annotations

from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import Q


class PlatformSettings(models.Model):
    """Singleton table (id=1) holding global platform parameters.

    Tariff/commission fields are snapshotted onto each Order at checkout;
    operational fields (timeouts, courier cash limit) are read live.
    """

    id = models.PositiveSmallIntegerField(
        primary_key=True,
        default=1,
        editable=False,
    )
    commission_percent = models.DecimalField(
        "Глобальна комісія (%)",
        max_digits=5,
        decimal_places=2,
        default=Decimal("15.00"),
    )
    delivery_base_fee = models.DecimalField(
        "Базова ставка доставки (грн)",
        max_digits=10,
        decimal_places=2,
        default=Decimal("40.00"),
    )
    delivery_fee_per_km = models.DecimalField(
        "Тариф доставки за км (грн/км)",
        max_digits=10,
        decimal_places=2,
        default=Decimal("10.00"),
    )
    max_delivery_distance_km = models.DecimalField(
        "Максимальна відстань доставки (км)",
        max_digits=6,
        decimal_places=2,
        default=Decimal("15.00"),
    )
    partner_confirm_timeout_min = models.PositiveSmallIntegerField(
        "Таймаут підтвердження партнером (хв)",
        default=10,
    )
    courier_search_timeout_min = models.PositiveSmallIntegerField(
        "Таймаут пошуку кур'єра (хв)",
        default=30,
    )
    courier_cash_limit = models.DecimalField(
        "Ліміт готівки на руках у кур'єра (грн)",
        max_digits=10,
        decimal_places=2,
        default=Decimal("2000.00"),
    )
    default_min_order_amount = models.DecimalField(
        "Мінімальна сума замовлення за замовчуванням (грн)",
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
        help_text="Діє для закладів, у яких не задано індивідуальний мінімум (0.00 = без обмеження).",
    )
    require_delivery_pin = models.BooleanField(
        "Вимагати 4-значний PIN-код при врученні",
        default=True,
        help_text="Кур'єр має ввести 4-значний код від клієнта для підтвердження доставки (T13).",
    )
    courier_pickup_sla_min = models.PositiveSmallIntegerField(
        "SLA забору замовлення кур'єром (хв)",
        default=20,
        help_text="Поріг попередження про затримку кур'єра у статусі «Кур'єр призначений».",
    )
    delivery_sla_min = models.PositiveSmallIntegerField(
        "SLA доставки замовлення (хв)",
        default=45,
        help_text="Поріг попередження про затримку у статусі «В дорозі».",
    )
    courier_requeue_grace_min = models.PositiveSmallIntegerField(
        "Додатковий час пошуку після повернення в чергу (хв)",
        default=15,
        help_text="Мінімальний час очікування нового кур'єра після T10/зняття кур'єра до таймауту T8.",
    )
    updated_at = models.DateTimeField("Оновлено", auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="Хто змінив",
    )

    class Meta:
        verbose_name = "Параметри платформи"
        verbose_name_plural = "Параметри платформи"
        constraints = [
            models.CheckConstraint(
                condition=Q(id=1),
                name="core_settings_singleton",
            ),
            models.CheckConstraint(
                condition=Q(
                    commission_percent__gte=Decimal("0.00"),
                    commission_percent__lte=Decimal("100.00"),
                ),
                name="core_settings_commission_range",
            ),
            models.CheckConstraint(
                condition=Q(
                    delivery_base_fee__gte=Decimal("0.00"),
                    delivery_fee_per_km__gte=Decimal("0.00"),
                    courier_cash_limit__gte=Decimal("0.00"),
                    default_min_order_amount__gte=Decimal("0.00"),
                ),
                name="core_settings_fees_non_negative",
            ),
            models.CheckConstraint(
                condition=Q(max_delivery_distance_km__gt=Decimal("0.00")),
                name="core_settings_max_distance_positive",
            ),
            models.CheckConstraint(
                condition=Q(
                    partner_confirm_timeout_min__gte=1,
                    partner_confirm_timeout_min__lte=1440,
                    courier_search_timeout_min__gte=1,
                    courier_search_timeout_min__lte=1440,
                    courier_pickup_sla_min__gte=1,
                    courier_pickup_sla_min__lte=1440,
                    delivery_sla_min__gte=1,
                    delivery_sla_min__lte=1440,
                    courier_requeue_grace_min__gte=0,
                    courier_requeue_grace_min__lte=1440,
                ),
                name="core_settings_timeouts_range",
            ),
        ]

    def __str__(self) -> str:
        return "Параметри платформи SmartDelivery"

    @classmethod
    def load(cls) -> "PlatformSettings":
        """Return the singleton PlatformSettings row (id=1), creating it if absent."""
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class TicketCategory(models.TextChoices):
    """Structured support ticket categories across all platform roles (C1)."""

    COURIER_EMERGENCY = "courier_emergency", "Терміновий форс-мажор кур'єра"
    ORDER_STUCK = "order_stuck", "Затримка / зависання замовлення"
    DEBT_DISPUTE = "debt_dispute", "Оскарження заборгованості"
    DELIVERY_QUALITY = "delivery_quality", "Проблема з доставленим замовленням"
    PARTNER_ISSUE = "partner_issue", "Проблема закладу із замовленням"
    FINANCE_QUESTION = "finance_question", "Питання щодо фінансів / виплат"
    OTHER = "other", "Інше звернення"


class TicketStatus(models.TextChoices):
    """Support ticket processing states (named `ticket_status` to keep Order.status AST guard clean)."""

    OPEN = "open", "Відкрито"
    IN_PROGRESS = "in_progress", "В роботі"
    RESOLVED = "resolved", "Вирішено"


class SupportTicket(models.Model):
    """Structured internal support ticket connecting Client, Partner, and Courier with Admin (C1)."""

    Category = TicketCategory
    Status = TicketStatus

    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="support_tickets",
        verbose_name="Автор звернення",
    )
    author_role = models.CharField(
        "Роль автора",
        max_length=16,
    )
    category = models.CharField(
        "Категорія",
        max_length=32,
        choices=TicketCategory.choices,
        default=TicketCategory.OTHER,
    )
    order = models.ForeignKey(
        "orders.Order",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="support_tickets",
        verbose_name="Замовлення",
    )
    debt = models.ForeignKey(
        "finance.ClientDebt",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="support_tickets",
        verbose_name="Заборгованість",
    )
    subject = models.CharField("Тема звернення", max_length=160)
    message = models.TextField("Опис проблеми", max_length=2000)
    ticket_status = models.CharField(
        "Статус звернення",
        max_length=16,
        choices=TicketStatus.choices,
        default=TicketStatus.OPEN,
    )
    admin_reply = models.TextField(
        "Відповідь адміністратора",
        max_length=2000,
        blank=True,
        default="",
    )
    handled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="handled_support_tickets",
        verbose_name="Обробив адміністратор",
    )
    created_at = models.DateTimeField("Створено", auto_now_add=True)
    updated_at = models.DateTimeField("Оновлено", auto_now=True)
    resolved_at = models.DateTimeField("Вирішено", null=True, blank=True)

    class Meta:
        verbose_name = "Звернення до підтримки"
        verbose_name_plural = "Звернення до підтримки"
        ordering = ("-created_at", "-id")
        constraints = [
            models.CheckConstraint(
                condition=Q(category__in=TicketCategory.values),
                name="core_ticket_category_valid",
            ),
            models.CheckConstraint(
                condition=Q(ticket_status__in=TicketStatus.values),
                name="core_ticket_status_valid",
            ),
            models.UniqueConstraint(
                fields=["author", "category", "order"],
                condition=Q(
                    order__isnull=False,
                    ticket_status__in=[TicketStatus.OPEN, TicketStatus.IN_PROGRESS],
                ),
                name="core_ticket_one_active_per_order_cat",
                violation_error_message="У вас уже є активне звернення цієї категорії для цього замовлення.",
            ),
        ]
        indexes = [
            models.Index(
                fields=["ticket_status", "-created_at"],
                name="core_ticket_status_created_idx",
            ),
            models.Index(
                fields=["author", "-created_at"],
                name="core_ticket_author_created_idx",
            ),
        ]

    def __str__(self) -> str:
        order_part = f" [Замовлення #{self.order_id}]" if self.order_id else ""
        return f"Тікет #{self.pk}{order_part}: {self.subject}"

    @property
    def is_urgent(self) -> bool:
        return (
            self.category == TicketCategory.COURIER_EMERGENCY
            and self.ticket_status != TicketStatus.RESOLVED
        )
