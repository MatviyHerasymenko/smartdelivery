"""Transactional service layer for SupportTicket creation and admin resolution (C1)."""

from __future__ import annotations

from django.db import IntegrityError, transaction
from django.utils import timezone

from accounts.models import User, UserRole
from core.exceptions import DomainError, ValidationFailed
from core.models import SupportTicket, TicketCategory, TicketStatus


ROLE_ALLOWED_TICKET_CATEGORIES: dict[str, tuple[TicketCategory, ...]] = {
    UserRole.CLIENT: (
        TicketCategory.DELIVERY_QUALITY,
        TicketCategory.ORDER_STUCK,
        TicketCategory.DEBT_DISPUTE,
        TicketCategory.OTHER,
    ),
    UserRole.PARTNER: (
        TicketCategory.PARTNER_ISSUE,
        TicketCategory.ORDER_STUCK,
        TicketCategory.FINANCE_QUESTION,
        TicketCategory.OTHER,
    ),
    UserRole.COURIER: (
        TicketCategory.COURIER_EMERGENCY,
        TicketCategory.ORDER_STUCK,
        TicketCategory.FINANCE_QUESTION,
        TicketCategory.OTHER,
    ),
    UserRole.ADMIN: tuple(TicketCategory),
}


def _assert_admin_actor(actor: User) -> None:
    if not actor.is_authenticated or not actor.is_active or not actor.is_staff or actor.role != UserRole.ADMIN:
        raise DomainError(
            "Дія доступна лише активному адміністратору.",
            code="forbidden",
            http_status=403,
        )


def _validate_order_access(author: User, order_id: int):
    """Verify the user has a legitimate relationship to the referenced order."""
    from orders.models import Order, OrderStatusTransition

    order = Order.objects.select_related("venue").filter(pk=order_id).first()
    if order is None:
        raise ValidationFailed(f"Замовлення №{order_id} не знайдено.")

    if author.role == UserRole.ADMIN:
        return order
    if author.role == UserRole.CLIENT and order.client_id == author.pk:
        return order
    if author.role == UserRole.PARTNER and order.venue.owner_id == author.pk:
        return order
    if author.role == UserRole.COURIER:
        if order.courier_id == author.pk:
            return order
        was_assigned = OrderStatusTransition.objects.filter(
            order_id=order.pk,
            courier_id=author.pk,
        ).exists()
        if was_assigned:
            return order

    raise DomainError(
        "Неможливо прив'язати чуже замовлення до звернення підтримки.",
        code="forbidden",
        http_status=403,
    )


def _validate_debt_access(author: User, debt_id: int):
    from finance.models import ClientDebt

    debt = ClientDebt.objects.select_related("order").filter(pk=debt_id).first()
    if debt is None:
        raise ValidationFailed(f"Заборгованість #{debt_id} не знайдено.")
    if author.role != UserRole.ADMIN and debt.client_id != author.pk:
        raise DomainError(
            "Неможливо оскаржити чужу заборгованість.",
            code="forbidden",
            http_status=403,
        )
    return debt


@transaction.atomic
def create_support_ticket(
    author: User,
    *,
    category: str,
    subject: str,
    message: str,
    order_id: int | None = None,
    debt_id: int | None = None,
) -> SupportTicket:
    """Create a validated support ticket for Client, Partner, or Courier."""
    if not author.is_authenticated or not author.is_active:
        raise DomainError(
            "Звернення доступні лише активним авторизованим користувачам.",
            code="forbidden",
            http_status=403,
        )

    if category not in TicketCategory.values:
        raise ValidationFailed("Оберіть коректну категорію звернення.")

    allowed_categories = ROLE_ALLOWED_TICKET_CATEGORIES.get(
        author.role,
        ROLE_ALLOWED_TICKET_CATEGORIES[UserRole.CLIENT],
    )
    if category not in {c.value for c in allowed_categories}:
        raise DomainError(
            "Обрана категорія звернення недоступна для вашої ролі.",
            code="forbidden",
            http_status=403,
        )

    cleaned_subject = (subject or "").strip()
    if not cleaned_subject:
        raise ValidationFailed("Вкажіть тему звернення.")
    if len(cleaned_subject) > 160:
        raise ValidationFailed("Тема звернення не повинна перевищувати 160 символів.")

    cleaned_message = (message or "").strip()
    if not cleaned_message:
        raise ValidationFailed("Опишіть вашу ситуацію або проблему.")
    if len(cleaned_message) > 2000:
        raise ValidationFailed("Опис звернення не повинен перевищувати 2000 символів.")

    order_obj = _validate_order_access(author, order_id) if order_id else None
    debt_obj = _validate_debt_access(author, debt_id) if debt_id else None

    if debt_obj is not None:
        if order_obj is None:
            order_obj = debt_obj.order
        elif debt_obj.order_id != order_obj.pk:
            raise ValidationFailed(
                "Обрана заборгованість не відповідає вказаному замовленню."
            )

    if order_obj is not None:
        duplicate_exists = SupportTicket.objects.filter(
            author=author,
            category=category,
            order=order_obj,
            ticket_status__in=[TicketStatus.OPEN, TicketStatus.IN_PROGRESS],
        ).exists()
        if duplicate_exists:
            raise ValidationFailed(
                "У вас уже є активне звернення цієї категорії по цьому замовленню. "
                "Дочекайтеся відповіді адміністратора."
            )

    try:
        return SupportTicket.objects.create(
            author=author,
            author_role=author.role,
            category=category,
            order=order_obj,
            debt=debt_obj,
            subject=cleaned_subject,
            message=cleaned_message,
            ticket_status=TicketStatus.OPEN,
        )
    except IntegrityError as exc:
        raise ValidationFailed(
            "У вас уже є активне звернення цієї категорії по цьому замовленню."
        ) from exc


@transaction.atomic
def take_support_ticket_in_progress(ticket_id: int, actor: User) -> SupportTicket:
    """Move an open support ticket into `in_progress` and assign the handling admin."""
    _assert_admin_actor(actor)
    ticket = SupportTicket.objects.select_for_update().filter(pk=ticket_id).first()
    if ticket is None:
        raise ValidationFailed("Звернення підтримки не знайдено.")
    if ticket.ticket_status == TicketStatus.RESOLVED:
        raise ValidationFailed("Це звернення вже вирішено.")

    ticket.ticket_status = TicketStatus.IN_PROGRESS
    ticket.handled_by = actor
    ticket.save(update_fields=["ticket_status", "handled_by", "updated_at"])
    return ticket


@transaction.atomic
def resolve_support_ticket(
    ticket_id: int,
    actor: User,
    *,
    admin_reply: str,
) -> SupportTicket:
    """Resolve a support ticket with a mandatory administrator reply."""
    _assert_admin_actor(actor)
    cleaned_reply = (admin_reply or "").strip()
    if not cleaned_reply:
        raise ValidationFailed("Вкажіть відповідь користувачу перед закриттям звернення.")
    if len(cleaned_reply) > 2000:
        raise ValidationFailed("Відповідь не повинна перевищувати 2000 символів.")

    ticket = SupportTicket.objects.select_for_update().filter(pk=ticket_id).first()
    if ticket is None:
        raise ValidationFailed("Звернення підтримки не знайдено.")
    if ticket.ticket_status == TicketStatus.RESOLVED:
        raise ValidationFailed("Це звернення вже вирішено.")

    ticket.ticket_status = TicketStatus.RESOLVED
    ticket.admin_reply = cleaned_reply
    ticket.handled_by = actor
    ticket.resolved_at = timezone.now()
    ticket.save(
        update_fields=[
            "ticket_status",
            "admin_reply",
            "handled_by",
            "resolved_at",
            "updated_at",
        ]
    )
    return ticket
