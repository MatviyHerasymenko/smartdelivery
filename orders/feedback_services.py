"""Service layer for lightweight post-delivery client quality feedback (G3)."""

from __future__ import annotations

from django.db import IntegrityError, transaction

from accounts.models import User, UserRole
from core.exceptions import DomainError, ValidationFailed
from orders.constants import OrderStatus
from orders.models import Order, OrderFeedback


@transaction.atomic
def submit_order_feedback(
    order_id: int,
    client: User,
    *,
    is_satisfied: bool,
    comment: str = "",
) -> OrderFeedback:
    """Record one-click quality confirmation for a delivered order in a separate table."""
    if not client.is_authenticated or not client.is_active or client.role != UserRole.CLIENT:
        raise DomainError(
            "Оцінити якість доставки може лише клієнт.",
            code="forbidden",
            http_status=403,
        )

    order = Order.objects.filter(pk=order_id).first()
    if order is None:
        raise ValidationFailed("Замовлення не знайдено.")
    if order.client_id != client.pk:
        raise DomainError(
            "Недостатньо прав для оцінки чужого замовлення.",
            code="forbidden",
            http_status=403,
        )
    if order.status != OrderStatus.DELIVERED:
        raise ValidationFailed("Підтвердити якість можна лише для доставленого замовлення.")

    cleaned_comment = (comment or "").strip()
    if len(cleaned_comment) > 500:
        raise ValidationFailed("Коментар не повинен перевищувати 500 символів.")

    existing = OrderFeedback.objects.filter(order=order).first()
    if existing is not None:
        return existing

    try:
        return OrderFeedback.objects.create(
            order=order,
            client=client,
            is_satisfied=bool(is_satisfied),
            comment=cleaned_comment,
        )
    except IntegrityError:
        return OrderFeedback.objects.get(order=order)
