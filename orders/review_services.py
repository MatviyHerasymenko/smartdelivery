"""Service layer for client ratings and reviews of venues and couriers.

Invariants enforced here:
- Only an authenticated, active client who owns the order may submit reviews.
- Reviews are allowed strictly for `delivered` orders (and courier reviews require
  an assigned courier on that order).
- Each delivered order may have at most one `VenueReview` and one `CourierReview`
  (guaranteed both by service checks and `OneToOneField` UNIQUE constraints in PostgreSQL).
- Ratings are strictly integers in 1..5 (`CheckConstraint` also enforces this in PostgreSQL).
- Moderation (`set_review_visibility`) is restricted to active administrators and toggles
  `is_visible` without deleting audit history.
"""

from __future__ import annotations

from typing import Any

from django.db import IntegrityError, transaction

from accounts.models import User, UserRole
from core.exceptions import DomainError, ValidationFailed
from orders.constants import OrderStatus
from orders.models import CourierReview, Order, VenueReview

MIN_REVIEW_RATING = 1
MAX_REVIEW_RATING = 5
MAX_REVIEW_COMMENT_LENGTH = 1000


def _parse_rating(raw_value: Any, *, field_label: str) -> int:
    """Strictly parse an integer star rating in [1, 5] (rejects booleans and floats)."""
    if isinstance(raw_value, bool) or raw_value is None:
        raise ValidationFailed(f"Оберіть оцінку ({field_label}) від 1 до 5 зірок.")
    if isinstance(raw_value, int):
        rating = raw_value
    elif isinstance(raw_value, str):
        cleaned = raw_value.strip()
        if not cleaned.isdigit():
            raise ValidationFailed(f"Оцінка ({field_label}) має бути цілим числом від 1 до 5.")
        rating = int(cleaned)
    else:
        raise ValidationFailed(f"Оцінка ({field_label}) має бути цілим числом від 1 до 5.")

    if rating < MIN_REVIEW_RATING or rating > MAX_REVIEW_RATING:
        raise ValidationFailed(f"Оцінка ({field_label}) має бути в межах від 1 до 5.")
    return rating


def _clean_comment(raw_comment: str | None, *, field_label: str) -> str:
    cleaned = (raw_comment or "").strip()
    if len(cleaned) > MAX_REVIEW_COMMENT_LENGTH:
        raise ValidationFailed(
            f"Текст відгуку ({field_label}) не повинен перевищувати {MAX_REVIEW_COMMENT_LENGTH} символів."
        )
    return cleaned


def _get_reviewable_order(order_id: int, client: User) -> Order:
    """Verify client role, order ownership, and delivered status."""
    if not client.is_authenticated or not client.is_active or client.role != UserRole.CLIENT:
        raise DomainError(
            "Залишити відгук та оцінку може лише клієнт.",
            code="forbidden",
            http_status=403,
        )

    order = (
        Order.objects.select_related("venue", "courier__user")
        .filter(pk=order_id)
        .first()
    )
    if order is None:
        raise ValidationFailed("Замовлення не знайдено.")
    if order.client_id != client.pk:
        raise DomainError(
            "Недостатньо прав для оцінювання чужого замовлення.",
            code="forbidden",
            http_status=403,
        )
    if order.status != OrderStatus.DELIVERED:
        raise ValidationFailed(
            "Залишити відгук можна лише після успішної доставки замовлення."
        )
    return order


@transaction.atomic
def submit_venue_review(
    order_id: int,
    client: User,
    *,
    rating: int | str,
    comment: str = "",
) -> VenueReview:
    """Create a 1–5 star review for the order's venue."""
    order = _get_reviewable_order(order_id, client)
    parsed_rating = _parse_rating(rating, field_label="заклад")
    cleaned_comment = _clean_comment(comment, field_label="заклад")

    if VenueReview.objects.filter(order=order).exists():
        raise ValidationFailed("Ви вже залишили відгук про заклад для цього замовлення.")

    try:
        return VenueReview.objects.create(
            order=order,
            venue=order.venue,
            client=client,
            rating=parsed_rating,
            comment=cleaned_comment,
        )
    except IntegrityError as exc:
        raise ValidationFailed(
            "Ви вже залишили відгук про заклад для цього замовлення."
        ) from exc


@transaction.atomic
def submit_courier_review(
    order_id: int,
    client: User,
    *,
    rating: int | str,
    comment: str = "",
) -> CourierReview:
    """Create a 1–5 star review for the courier who delivered the order."""
    order = _get_reviewable_order(order_id, client)
    if order.courier_id is None:
        raise ValidationFailed("Для цього замовлення не призначено кур'єра.")

    parsed_rating = _parse_rating(rating, field_label="кур'єр")
    cleaned_comment = _clean_comment(comment, field_label="кур'єр")

    if CourierReview.objects.filter(order=order).exists():
        raise ValidationFailed("Ви вже залишили відгук про кур'єра для цього замовлення.")

    try:
        return CourierReview.objects.create(
            order=order,
            courier=order.courier,
            client=client,
            rating=parsed_rating,
            comment=cleaned_comment,
        )
    except IntegrityError as exc:
        raise ValidationFailed(
            "Ви вже залишили відгук про кур'єра для цього замовлення."
        ) from exc


@transaction.atomic
def submit_order_reviews(
    order_id: int,
    client: User,
    *,
    venue_rating: int | str | None = None,
    venue_comment: str = "",
    courier_rating: int | str | None = None,
    courier_comment: str = "",
) -> dict[str, VenueReview | CourierReview | None]:
    """Atomically submit venue review, courier review, or both from a single client form."""
    has_venue_input = venue_rating is not None and str(venue_rating).strip() != ""
    has_courier_input = courier_rating is not None and str(courier_rating).strip() != ""

    if not has_venue_input and not has_courier_input:
        raise ValidationFailed("Оберіть оцінку (від 1 до 5 зірок) для закладу та/або кур'єра.")

    # Verify permissions & delivered status before creating either review.
    order = _get_reviewable_order(order_id, client)

    created_venue: VenueReview | None = None
    created_courier: CourierReview | None = None

    if has_venue_input:
        created_venue = submit_venue_review(
            order.pk,
            client,
            rating=venue_rating,
            comment=venue_comment,
        )

    if has_courier_input:
        created_courier = submit_courier_review(
            order.pk,
            client,
            rating=courier_rating,
            comment=courier_comment,
        )

    return {
        "venue_review": created_venue,
        "courier_review": created_courier,
    }


@transaction.atomic
def set_review_visibility(
    review: VenueReview | CourierReview,
    actor: User,
    *,
    is_visible: bool,
) -> VenueReview | CourierReview:
    """Admin moderation service: hide or restore a review without deleting records."""
    if not actor.is_authenticated or not actor.is_active or (
        not actor.is_staff or actor.role != UserRole.ADMIN
    ):
        raise DomainError(
            "Модерувати відгуки може лише адміністратор платформи.",
            code="forbidden",
            http_status=403,
        )

    review.is_visible = bool(is_visible)
    review.save(update_fields=["is_visible", "updated_at"])
    return review
