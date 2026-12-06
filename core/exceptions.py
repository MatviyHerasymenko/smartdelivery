"""Domain exception hierarchy with machine-readable error codes and Ukrainian messages."""

from __future__ import annotations

from typing import Any


class DomainError(Exception):
    """Base domain exception mapped to structured JSON or UI error feedback."""

    default_code: str = "domain_error"
    default_message: str = "Помилка виконання операції."
    http_status: int = 400

    def __init__(
        self,
        message: str | None = None,
        *,
        code: str | None = None,
        http_status: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.message = message if message is not None else self.default_message
        self.code = code if code is not None else self.default_code
        if http_status is not None:
            self.http_status = http_status
        self.details = details or {}
        super().__init__(self.message)


class InvalidTransition(DomainError):
    default_code = "invalid_transition"
    default_message = "Недопустимий перехід статусу замовлення."
    http_status = 409


class OrderUnavailable(DomainError):
    default_code = "order_unavailable"
    default_message = "Замовлення вже недоступне або його прийняв інший кур'єр."
    http_status = 409


class CourierBusy(DomainError):
    default_code = "courier_busy"
    default_message = "Кур'єр уже має активне замовлення."
    http_status = 409


class CashLimitReached(DomainError):
    default_code = "cash_limit_reached"
    default_message = "Досягнуто ліміт готівки на руках. Здайте готівку адміністратору."
    http_status = 409


class CartVenueConflict(DomainError):
    default_code = "cart_venue_conflict"
    default_message = "У кошику вже є позиції з іншого закладу."
    http_status = 409


class ValidationFailed(DomainError):
    default_code = "validation_failed"
    default_message = "Передано некоректні дані."
    http_status = 400


class ImmutableRecordError(DomainError):
    default_code = "immutable_record"
    default_message = "Запис є незмінним і не може бути змінений або видалений."
    http_status = 409
