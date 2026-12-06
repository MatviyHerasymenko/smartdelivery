"""Service layer for idempotent order checkout with quote verification and snapshots.

Implements 02_DB_SCHEMA.md §10.1–10.2:
- GET checkout (`prepare_checkout`): builds a live server quote, generates a unique
  `checkout_token` (UUID), and stores its SHA-256 `fingerprint` in the server session.
- POST checkout (`create_order_from_cart`): acquires `ClientProfile FOR UPDATE`,
  checks idempotency by `checkout_token`, verifies absence of open client debt
  (`_has_open_debt` -> `finance.selectors.has_open_debt`), re-validates
  venue schedule, delivery distance, stop-lists, and quote fingerprint, persists
  immutable Order / OrderItem / OrderItemModifier snapshots, and clears the cart.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction

from accounts.models import ClientProfile, User, UserRole
from core.exceptions import DomainError, ValidationFailed
from core.validators import validate_ua_phone
from orders.constants import OrderStatus, PaymentMethod, PaymentStatus
from orders.models import Cart, Order, OrderItem, OrderItemModifier
from orders.pricing import CheckoutQuote, build_checkout_quote

CHECKOUT_QUOTES_SESSION_KEY = "orders_checkout_quotes"
MAX_STORED_CHECKOUT_QUOTES = 10


class QuoteChangedError(DomainError):
    """Raised when live prices, stop-list, tariff, or address drifted since GET checkout."""

    default_code = "quote_changed"
    default_message = (
        "Ціни, наявність позицій, тариф або адреса доставки змінилися. "
        "Перевірте оновлений підсумок та підтвердьте замовлення повторно."
    )
    http_status = 409


class OpenDebtError(DomainError):
    """Raised when a client has an unpaid open debt blocking new orders."""

    default_code = "open_debt_exists"
    default_message = (
        "У вас є непогашена заборгованість. Погасіть її у профілі, щоб оформити нове замовлення."
    )
    http_status = 409


@dataclass(frozen=True)
class PreparedCheckout:
    """Result of `prepare_checkout`: fresh idempotency token paired with a live quote."""

    checkout_token: uuid.UUID
    quote: CheckoutQuote


def _has_open_debt(client: User) -> bool:
    """Check whether the client has an open unpaid debt blocking checkout."""
    from finance.selectors import has_open_debt

    return has_open_debt(client)


def _assert_client_user(client: User) -> None:
    if not client.is_authenticated or not client.is_active or client.role != UserRole.CLIENT:
        raise DomainError(
            "Оформлення замовлення доступне лише для активних клієнтів.",
            code="forbidden",
            http_status=403,
        )


def _parse_checkout_token(raw_token: uuid.UUID | str) -> uuid.UUID:
    if isinstance(raw_token, uuid.UUID):
        return raw_token
    try:
        return uuid.UUID(str(raw_token).strip())
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValidationFailed("Некоректний токен форми оформлення.") from exc


def _store_quote_in_session(session: Any, token: uuid.UUID, quote: CheckoutQuote) -> None:
    if session is None:
        return
    quotes = dict(session.get(CHECKOUT_QUOTES_SESSION_KEY) or {})
    quotes[str(token)] = {
        "fingerprint": quote.fingerprint,
        "items_total": str(quote.items_total),
        "delivery_fee": str(quote.delivery_fee),
        "total": str(quote.total),
        "distance_km": str(quote.distance_km),
    }
    # Keep only the most recent tokens so the session stays bounded.
    while len(quotes) > MAX_STORED_CHECKOUT_QUOTES:
        oldest_key = next(iter(quotes))
        quotes.pop(oldest_key, None)
    session[CHECKOUT_QUOTES_SESSION_KEY] = quotes
    session.modified = True


def _pop_quote_from_session(session: Any, token: uuid.UUID) -> None:
    if session is None:
        return
    quotes = dict(session.get(CHECKOUT_QUOTES_SESSION_KEY) or {})
    if str(token) in quotes:
        quotes.pop(str(token), None)
        session[CHECKOUT_QUOTES_SESSION_KEY] = quotes
        session.modified = True


def _resolve_checkout_coords(
    client: User,
    session: Any,
    delivery_lat: Decimal | str | None,
    delivery_lng: Decimal | str | None,
    delivery_address_text: str | None,
) -> tuple[Decimal, Decimal, str]:
    if delivery_lat is not None and delivery_lng is not None:
        return Decimal(str(delivery_lat)), Decimal(str(delivery_lng)), (
            delivery_address_text if delivery_address_text is not None else ""
        )

    profile = ClientProfile.objects.filter(user=client).first()
    if profile and profile.delivery_lat is not None and profile.delivery_lng is not None:
        return (
            profile.delivery_lat,
            profile.delivery_lng,
            delivery_address_text
            if delivery_address_text is not None
            else profile.delivery_address_text,
        )

    if session is not None:
        raw_lat = session.get("catalog_delivery_lat")
        raw_lng = session.get("catalog_delivery_lng")
        raw_addr = session.get("catalog_delivery_address_text", "")
        if raw_lat is not None and raw_lng is not None:
            return (
                Decimal(str(raw_lat)),
                Decimal(str(raw_lng)),
                delivery_address_text if delivery_address_text is not None else str(raw_addr),
            )

    raise ValidationFailed("Вкажіть адресу доставки на карті перед оформленням замовлення.")


def prepare_checkout(
    client: User,
    session: Any,
    *,
    delivery_lat: Decimal | str | None = None,
    delivery_lng: Decimal | str | None = None,
    delivery_address_text: str | None = None,
    now: datetime | None = None,
) -> PreparedCheckout:
    """Compute a fresh checkout quote and store its SHA-256 fingerprint under a new token."""
    _assert_client_user(client)
    if _has_open_debt(client):
        raise OpenDebtError()

    cart = Cart.objects.filter(client=client).select_related("venue").first()
    if cart is None or cart.venue_id is None:
        raise ValidationFailed("Кошик порожній. Додайте позиції перед оформленням.")

    lat, lng, addr_text = _resolve_checkout_coords(
        client,
        session,
        delivery_lat,
        delivery_lng,
        delivery_address_text,
    )
    quote = build_checkout_quote(
        cart,
        delivery_lat=lat,
        delivery_lng=lng,
        delivery_address_text=addr_text,
        now=now,
    )

    token = uuid.uuid4()
    _store_quote_in_session(session, token, quote)
    return PreparedCheckout(checkout_token=token, quote=quote)


def _validate_contact_phone(phone: str) -> str:
    cleaned = (phone or "").strip()
    if not cleaned:
        raise ValidationFailed("Вкажіть контактний телефон у форматі +380XXXXXXXXX.")
    try:
        validate_ua_phone(cleaned)
    except DjangoValidationError as exc:
        raise ValidationFailed(exc.messages[0]) from exc
    return cleaned


def create_order_from_cart(
    client: User,
    *,
    checkout_token: uuid.UUID | str,
    payment_method: str,
    address_lat: Decimal | str,
    address_lng: Decimal | str,
    address_text: str = "",
    delivery_entrance: str = "",
    delivery_floor: str = "",
    delivery_apartment: str = "",
    delivery_intercom: str = "",
    contact_phone: str,
    comment: str = "",
    courier_comment: str = "",
    cash_change_from: Decimal | str | None = None,
    session: Any = None,
    now: datetime | None = None,
) -> tuple[Order, bool]:
    """Atomically create an Order snapshot from the client's cart (idempotent by token).

    Returns `(order, created)`:
    - `(order, True)` when a new order is created;
    - `(existing_order, False)` when a duplicate request arrives with the same
      `checkout_token` (sequentially or concurrently).

    Lock order (02_DB_SCHEMA.md §9.5): `ClientProfile -> Cart`.
    """
    _assert_client_user(client)
    token_uuid = _parse_checkout_token(checkout_token)

    # Fast-path idempotency check before taking any row locks.
    existing = Order.objects.filter(checkout_token=token_uuid, client=client).first()
    if existing is not None:
        return existing, False

    if payment_method not in PaymentMethod.values:
        raise ValidationFailed("Оберіть коректний спосіб оплати (готівка або картка).")

    cleaned_phone = _validate_contact_phone(contact_phone)
    cleaned_address = (address_text or "").strip()
    if len(cleaned_address) > 255:
        raise ValidationFailed("Текст адреси не повинен перевищувати 255 символів.")
    cleaned_entrance = (delivery_entrance or "").strip()
    if len(cleaned_entrance) > 16:
        raise ValidationFailed("Поле «Під'їзд» не повинно перевищувати 16 символів.")
    cleaned_floor = (delivery_floor or "").strip()
    if len(cleaned_floor) > 16:
        raise ValidationFailed("Поле «Поверх» не повинно перевищувати 16 символів.")
    cleaned_apartment = (delivery_apartment or "").strip()
    if len(cleaned_apartment) > 32:
        raise ValidationFailed("Поле «Квартира / офіс» не повинно перевищувати 32 символи.")
    cleaned_intercom = (delivery_intercom or "").strip()
    if len(cleaned_intercom) > 32:
        raise ValidationFailed("Поле «Домофон» не повинно перевищувати 32 символи.")
    cleaned_comment = (comment or "").strip()
    if len(cleaned_comment) > 500:
        raise ValidationFailed("Коментар для закладу не повинен перевищувати 500 символів.")
    cleaned_courier_comment = (courier_comment or "").strip()
    if len(cleaned_courier_comment) > 300:
        raise ValidationFailed("Коментар для кур'єра не повинен перевищувати 300 символів.")

    parsed_cash_change: Decimal | None = None
    if cash_change_from is not None and str(cash_change_from).strip() != "":
        if payment_method != PaymentMethod.CASH:
            parsed_cash_change = None
        else:
            from core.money import MAX_MONEY_AMOUNT, money

            try:
                parsed_cash_change = money(cash_change_from)
            except (TypeError, ValueError, ValidationFailed) as exc:
                raise ValidationFailed("Вкажіть коректну суму купюри для решти.") from exc
            if parsed_cash_change <= Decimal("0.00"):
                raise ValidationFailed("Сума купюри для решти має бути більшою за 0 грн.")
            if parsed_cash_change > MAX_MONEY_AMOUNT:
                raise ValidationFailed(
                    f"Сума купюри для решти не може перевищувати {MAX_MONEY_AMOUNT} грн."
                )

    with transaction.atomic():
        # Serialize concurrent checkout/debt operations for this client.
        ClientProfile.objects.get_or_create(user=client)
        profile = ClientProfile.objects.select_for_update().get(pk=client.pk)

        # Authoritative idempotency check under ClientProfile lock (before cart check!).
        existing_any = Order.objects.filter(checkout_token=token_uuid).first()
        if existing_any is not None:
            if existing_any.client_id == client.pk:
                return existing_any, False
            raise ValidationFailed("Недійсний токен форми оформлення.")

        if _has_open_debt(client):
            raise OpenDebtError()

        cart = Cart.objects.select_for_update().filter(client=client).first()
        if cart is None or cart.venue_id is None:
            raise ValidationFailed("Кошик порожній. Додайте позиції перед оформленням.")

        # Recompute live quote strictly on the server (ignoring any client-posted prices).
        live_quote = build_checkout_quote(
            cart,
            delivery_lat=address_lat,
            delivery_lng=address_lng,
            delivery_address_text=cleaned_address,
            now=now,
        )

        # Verify quote fingerprint stored during GET checkout to protect against price/stop-list drift.
        if session is not None:
            stored_quotes = session.get(CHECKOUT_QUOTES_SESSION_KEY) or {}
            saved_entry = stored_quotes.get(str(token_uuid))
            if saved_entry is None or saved_entry.get("fingerprint") != live_quote.fingerprint:
                details: dict[str, Any] = {
                    "new_items_total": str(live_quote.items_total),
                    "new_delivery_fee": str(live_quote.delivery_fee),
                    "new_total": str(live_quote.total),
                }
                if saved_entry is not None:
                    details["old_items_total"] = saved_entry.get("items_total")
                    details["old_delivery_fee"] = saved_entry.get("delivery_fee")
                    details["old_total"] = saved_entry.get("total")
                raise QuoteChangedError(details=details)

        from core.money import MAX_MONEY_AMOUNT

        if live_quote.total > MAX_MONEY_AMOUNT:
            raise ValidationFailed(
                f"Загальна сума замовлення перевищує максимально допустиму межу ({MAX_MONEY_AMOUNT} грн)."
            )

        if parsed_cash_change is not None and parsed_cash_change < live_quote.total:
            raise ValidationFailed(
                f"Сума купюри для решти ({parsed_cash_change:.2f} грн) не може бути меншою "
                f"за загальну суму замовлення ({live_quote.total:.2f} грн)."
            )

        # Deterministic initial payment status (02_DB_SCHEMA.md §6.2 & §10.5).
        # Card payment is demonstrative for MVP (no real payment gateway).
        initial_payment_status = (
            PaymentStatus.PAID
            if payment_method == PaymentMethod.CARD
            else PaymentStatus.PENDING
        )

        try:
            with transaction.atomic():
                order = Order.objects.create(
                    checkout_token=token_uuid,
                    client=client,
                    venue=live_quote.venue,
                    status=OrderStatus.PENDING_PARTNER,
                    payment_method=payment_method,
                    payment_status=initial_payment_status,
                    delivery_address_text=live_quote.delivery_address_text,
                    delivery_entrance=cleaned_entrance,
                    delivery_floor=cleaned_floor,
                    delivery_apartment=cleaned_apartment,
                    delivery_intercom=cleaned_intercom,
                    delivery_lat=live_quote.delivery_lat,
                    delivery_lng=live_quote.delivery_lng,
                    contact_phone=cleaned_phone,
                    customer_comment=cleaned_comment,
                    courier_comment=cleaned_courier_comment,
                    cash_change_from=parsed_cash_change,
                    distance_km=live_quote.distance_km,
                    items_total=live_quote.items_total,
                    delivery_base_fee=live_quote.delivery_base_fee,
                    delivery_fee_per_km=live_quote.delivery_fee_per_km,
                    delivery_fee=live_quote.delivery_fee,
                    commission_percent=live_quote.commission_percent,
                )

                # Create immutable OrderItem and OrderItemModifier snapshots.
                for line in live_quote.lines:
                    order_item = OrderItem.objects.create(
                        order=order,
                        menu_item=line.menu_item,
                        item_name=line.menu_item.name,
                        base_price=line.base_price,
                        modifiers_price=line.modifiers_price,
                        quantity=line.quantity,
                    )
                    if line.modifiers:
                        OrderItemModifier.objects.bulk_create(
                            [
                                OrderItemModifier(
                                    order_item=order_item,
                                    modifier=mod,
                                    group_name=mod.group.name,
                                    modifier_name=mod.name,
                                    price_delta=mod.price_delta,
                                )
                                for mod in line.modifiers
                            ]
                        )
        except IntegrityError:
            # Fallback for race condition on checkout_token unique constraint.
            raced = Order.objects.filter(checkout_token=token_uuid, client=client).first()
            if raced is not None:
                return raced, False
            raise

        # Persist last used delivery address and structured details on ClientProfile.
        profile.delivery_lat = live_quote.delivery_lat
        profile.delivery_lng = live_quote.delivery_lng
        profile.delivery_address_text = live_quote.delivery_address_text
        profile.delivery_entrance = cleaned_entrance
        profile.delivery_floor = cleaned_floor
        profile.delivery_apartment = cleaned_apartment
        profile.delivery_intercom = cleaned_intercom
        profile.courier_notes = cleaned_courier_comment[:255]
        profile.save(
            update_fields=[
                "delivery_lat",
                "delivery_lng",
                "delivery_address_text",
                "delivery_entrance",
                "delivery_floor",
                "delivery_apartment",
                "delivery_intercom",
                "courier_notes",
            ]
        )

        # Clear the cart atomically inside the same checkout transaction.
        cart.items.all().delete()
        cart.venue = None
        cart.save(update_fields=["venue", "updated_at"])

    # Refresh to populate DB-generated columns (Order.total) and created_at.
    order.refresh_from_db()
    _pop_quote_from_session(session, token_uuid)
    return order, True
