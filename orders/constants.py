"""Domain constants, enums, and transition tuples for orders (02_DB_SCHEMA.md §6.1)."""

from __future__ import annotations

from django.db import models

MIN_ITEM_QUANTITY = 1
MAX_ITEM_QUANTITY = 50


class OrderStatus(models.TextChoices):
    PENDING_PARTNER = "pending_partner", "Очікує підтвердження партнера"
    PROCESSING = "processing", "В обробці"
    COURIER_ASSIGNED = "courier_assigned", "Кур'єр призначений"
    IN_DELIVERY = "in_delivery", "В дорозі"
    DELIVERED = "delivered", "Доставлено"
    CANCELLED = "cancelled", "Скасовано"
    DELIVERY_FAILED = "delivery_failed", "Не вдалось доставити"


class PaymentMethod(models.TextChoices):
    CASH = "cash", "Готівка при отриманні"
    CARD = "card", "Картка (демо)"


class PaymentStatus(models.TextChoices):
    PENDING = "pending", "Очікує оплати"
    PAID = "paid", "Сплачено"
    REFUNDED = "refunded", "Повернено"
    UNPAID = "unpaid", "Не сплачено"


class ActorRole(models.TextChoices):
    CLIENT = "client", "Клієнт"
    PARTNER = "partner", "Партнер"
    COURIER = "courier", "Кур'єр"
    ADMIN = "admin", "Адміністратор"
    SYSTEM = "system", "Система"


class ReasonCode(models.TextChoices):
    # Cancellation reasons
    PARTNER_REJECTED = "partner_rejected", "Заклад відхилив замовлення"
    CLIENT_CANCELLED = "client_cancelled", "Скасовано клієнтом"
    PARTNER_TIMEOUT = "partner_timeout", "Заклад не підтвердив замовлення"
    COURIER_TIMEOUT = "courier_timeout", "Кур'єра не знайдено"
    PARTNER_CANCELLED = "partner_cancelled", "Скасовано закладом"
    ADMIN_CANCELLED = "admin_cancelled", "Скасовано адміністратором"
    # Delivery failure reasons
    CLIENT_UNREACHABLE = "client_unreachable", "Клієнт не відповідає"
    CLIENT_REFUSED = "client_refused", "Клієнт відмовився від замовлення"
    WRONG_ADDRESS = "wrong_address", "Невірна адреса"
    OTHER = "other", "Інша причина"
    # Return to queue reasons (T10)
    COURIER_REFUSED = "courier_refused", "Кур'єр відмовився від замовлення"
    ADMIN_REMOVED_COURIER = "admin_removed_courier", "Адміністратор зняв кур'єра"


class Transition(models.IntegerChoices):
    PARTNER_CONFIRM = 1, "Підтвердження партнером"
    PARTNER_REJECT = 2, "Відхилення партнером"
    CLIENT_CANCEL = 3, "Скасування клієнтом"
    PARTNER_TIMEOUT = 4, "Таймаут підтвердження партнером"
    ADMIN_CANCEL_PENDING = 5, "Скасування адміністратором (очікує підтвердження)"
    COURIER_ACCEPT = 6, "Прийняття кур'єром"
    PARTNER_CANCEL_PROCESSING = 7, "Скасування партнером (в обробці)"
    COURIER_SEARCH_TIMEOUT = 8, "Таймаут пошуку кур'єра"
    ADMIN_CANCEL_PROCESSING = 9, "Скасування адміністратором (в обробці)"
    COURIER_RELEASE = 10, "Повернення в чергу"
    COURIER_PICKUP = 11, "Забір замовлення кур'єром"
    CANCEL_BEFORE_PICKUP = 12, "Скасування до забору"
    COURIER_DELIVER = 13, "Доставлено"
    COURIER_DELIVERY_FAILED = 14, "Не вдалось доставити"
    ADMIN_CANCEL_IN_DELIVERY = 15, "Скасування адміністратором (в дорозі)"


ACTIVE_COURIER_STATUSES: frozenset[str] = frozenset(
    {
        OrderStatus.COURIER_ASSIGNED,
        OrderStatus.IN_DELIVERY,
    }
)

FINAL_STATUSES: frozenset[str] = frozenset(
    {
        OrderStatus.DELIVERED,
        OrderStatus.CANCELLED,
        OrderStatus.DELIVERY_FAILED,
    }
)

COURIER_REQUIRED_STATUSES: frozenset[str] = frozenset(
    {
        OrderStatus.COURIER_ASSIGNED,
        OrderStatus.IN_DELIVERY,
        OrderStatus.DELIVERED,
        OrderStatus.DELIVERY_FAILED,
    }
)

CONFIRMED_REQUIRED_STATUSES: frozenset[str] = frozenset(
    {
        OrderStatus.PROCESSING,
        OrderStatus.COURIER_ASSIGNED,
        OrderStatus.IN_DELIVERY,
        OrderStatus.DELIVERED,
        OrderStatus.DELIVERY_FAILED,
    }
)

PICKUP_REQUIRED_STATUSES: frozenset[str] = frozenset(
    {
        OrderStatus.IN_DELIVERY,
        OrderStatus.DELIVERED,
        OrderStatus.DELIVERY_FAILED,
    }
)

CANCEL_REASON_CODES: frozenset[str] = frozenset(
    {
        ReasonCode.PARTNER_REJECTED,
        ReasonCode.CLIENT_CANCELLED,
        ReasonCode.PARTNER_TIMEOUT,
        ReasonCode.COURIER_TIMEOUT,
        ReasonCode.PARTNER_CANCELLED,
        ReasonCode.ADMIN_CANCELLED,
    }
)

FAILURE_REASON_CODES: frozenset[str] = frozenset(
    {
        ReasonCode.CLIENT_UNREACHABLE,
        ReasonCode.CLIENT_REFUSED,
        ReasonCode.WRONG_ADDRESS,
        ReasonCode.OTHER,
    }
)

RELEASE_REASON_CODES: frozenset[str] = frozenset(
    {
        ReasonCode.COURIER_REFUSED,
        ReasonCode.ADMIN_REMOVED_COURIER,
    }
)

REASON_TEXT_REQUIRED_CODES: frozenset[str] = frozenset(
    {
        ReasonCode.OTHER,
        ReasonCode.PARTNER_REJECTED,
        ReasonCode.PARTNER_CANCELLED,
        ReasonCode.ADMIN_CANCELLED,
    }
)

# Exact 17 valid (code, from_status, to_status, actor_role) tuples from TZ Table 4.1
# and 03_FSM_AND_FINANCE.md §2 for database-level CHECK constraint enforcement.
VALID_TRANSITION_TUPLES: tuple[tuple[int, str, str, str], ...] = (
    (Transition.PARTNER_CONFIRM, OrderStatus.PENDING_PARTNER, OrderStatus.PROCESSING, ActorRole.PARTNER),
    (Transition.PARTNER_REJECT, OrderStatus.PENDING_PARTNER, OrderStatus.CANCELLED, ActorRole.PARTNER),
    (Transition.CLIENT_CANCEL, OrderStatus.PENDING_PARTNER, OrderStatus.CANCELLED, ActorRole.CLIENT),
    (Transition.PARTNER_TIMEOUT, OrderStatus.PENDING_PARTNER, OrderStatus.CANCELLED, ActorRole.SYSTEM),
    (Transition.ADMIN_CANCEL_PENDING, OrderStatus.PENDING_PARTNER, OrderStatus.CANCELLED, ActorRole.ADMIN),
    (Transition.COURIER_ACCEPT, OrderStatus.PROCESSING, OrderStatus.COURIER_ASSIGNED, ActorRole.COURIER),
    (Transition.PARTNER_CANCEL_PROCESSING, OrderStatus.PROCESSING, OrderStatus.CANCELLED, ActorRole.PARTNER),
    (Transition.COURIER_SEARCH_TIMEOUT, OrderStatus.PROCESSING, OrderStatus.CANCELLED, ActorRole.SYSTEM),
    (Transition.ADMIN_CANCEL_PROCESSING, OrderStatus.PROCESSING, OrderStatus.CANCELLED, ActorRole.ADMIN),
    (Transition.COURIER_RELEASE, OrderStatus.COURIER_ASSIGNED, OrderStatus.PROCESSING, ActorRole.COURIER),
    (Transition.COURIER_RELEASE, OrderStatus.COURIER_ASSIGNED, OrderStatus.PROCESSING, ActorRole.ADMIN),
    (Transition.COURIER_PICKUP, OrderStatus.COURIER_ASSIGNED, OrderStatus.IN_DELIVERY, ActorRole.COURIER),
    (Transition.CANCEL_BEFORE_PICKUP, OrderStatus.COURIER_ASSIGNED, OrderStatus.CANCELLED, ActorRole.PARTNER),
    (Transition.CANCEL_BEFORE_PICKUP, OrderStatus.COURIER_ASSIGNED, OrderStatus.CANCELLED, ActorRole.ADMIN),
    (Transition.COURIER_DELIVER, OrderStatus.IN_DELIVERY, OrderStatus.DELIVERED, ActorRole.COURIER),
    (Transition.COURIER_DELIVERY_FAILED, OrderStatus.IN_DELIVERY, OrderStatus.DELIVERY_FAILED, ActorRole.COURIER),
    (Transition.ADMIN_CANCEL_IN_DELIVERY, OrderStatus.IN_DELIVERY, OrderStatus.CANCELLED, ActorRole.ADMIN),
)
