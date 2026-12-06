"""Session-backed guest shopping cart and automatic merge on client login (Г1).

Allows anonymous visitors to browse venues, open the modifier modal, preview totals,
and assemble a cart before logging in or registering. Authoritative prices and
modifier rules are always validated on the server against live catalog models.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from accounts.models import User, UserRole
from catalog.models import MenuItem, Modifier, Venue
from core.exceptions import CartVenueConflict, DomainError, ValidationFailed
from core.money import MONEY_ZERO, q2
from orders.cart_services import (
    _parse_modifier_ids,
    add_to_cart,
    make_configuration_key,
)
from orders.constants import MAX_ITEM_QUANTITY
from orders.pricing import (
    CartDisplayLine,
    CartSummary,
    validate_modifier_selection,
    validate_quantity,
)

GUEST_CART_SESSION_KEY = "sd_guest_cart"


@dataclass(frozen=True)
class GuestCartItemProxy:
    """Lightweight duck-typed stand-in for `CartItem` when rendering guest carts."""

    pk: int
    menu_item: MenuItem
    quantity: int


def _load_state(session: Any) -> dict[str, Any]:
    raw = session.get(GUEST_CART_SESSION_KEY)
    if not isinstance(raw, dict):
        return {"venue_id": None, "items": [], "next_line_id": 1}
    items = raw.get("items")
    if not isinstance(items, list):
        items = []
    return {
        "venue_id": raw.get("venue_id"),
        "items": list(items),
        "next_line_id": int(raw.get("next_line_id") or 1),
    }


def _save_state(session: Any, state: dict[str, Any]) -> None:
    if not state.get("items"):
        session.pop(GUEST_CART_SESSION_KEY, None)
    else:
        session[GUEST_CART_SESSION_KEY] = state
    session.modified = True


def get_guest_cart_items_count(session: Any) -> int:
    """Return total item units currently stored in the anonymous guest session cart."""
    state = _load_state(session)
    return sum(int(item.get("quantity") or 0) for item in state["items"])


def add_to_guest_cart(
    session: Any,
    *,
    menu_item_id: int,
    modifier_ids: Iterable[int | str] = (),
    quantity: int = 1,
    replace_venue: bool = False,
) -> dict[str, Any]:
    """Validate and add an item into the anonymous guest session cart."""
    valid_qty = validate_quantity(quantity)
    parsed_mod_ids = _parse_modifier_ids(modifier_ids)

    menu_item = (
        MenuItem.objects.filter(pk=menu_item_id)
        .select_related(
            "section",
            "section__venue",
            "section__venue__owner",
            "section__venue__category",
        )
        .first()
    )
    if menu_item is None:
        raise ValidationFailed("Позицію меню не знайдено.")

    venue = menu_item.section.venue
    if (
        not venue.is_active
        or not venue.owner.is_active
        or not venue.owner.is_verified
        or not venue.category.is_active
    ):
        raise ValidationFailed("Заклад наразі недоступний для замовлень.")

    modifiers = list(
        Modifier.objects.filter(pk__in=parsed_mod_ids).select_related("group")
    )
    if len(modifiers) != len(parsed_mod_ids):
        raise ValidationFailed("Один або декілька обраних модифікаторів не існують.")

    valid_modifiers = validate_modifier_selection(menu_item, modifiers)
    config_key = make_configuration_key(mod.pk for mod in valid_modifiers)
    valid_mod_ids = sorted(mod.pk for mod in valid_modifiers)

    state = _load_state(session)
    if not state["items"]:
        state["venue_id"] = None

    if state["venue_id"] is not None and int(state["venue_id"]) != venue.pk:
        if not replace_venue:
            current_venue = Venue.objects.filter(pk=state["venue_id"]).first()
            current_venue_name = current_venue.name if current_venue else "іншого закладу"
            raise CartVenueConflict(
                f"У кошику вже є позиції із закладу «{current_venue_name}». "
                f"Очистити кошик і додати позицію із «{venue.name}»?",
                details={
                    "current_venue_id": state["venue_id"],
                    "current_venue_name": current_venue_name,
                    "new_venue_id": venue.pk,
                    "new_venue_name": venue.name,
                },
            )
        state["items"] = []
        state["venue_id"] = venue.pk
    elif state["venue_id"] is None:
        state["venue_id"] = venue.pk

    for existing in state["items"]:
        if (
            int(existing.get("menu_item_id") or 0) == menu_item.pk
            and str(existing.get("config_key") or "") == config_key
        ):
            new_qty = int(existing.get("quantity") or 0) + valid_qty
            if new_qty > MAX_ITEM_QUANTITY:
                raise ValidationFailed(
                    f"Максимальна кількість однієї позиції в кошику — {MAX_ITEM_QUANTITY}."
                )
            existing["quantity"] = new_qty
            _save_state(session, state)
            return {
                "line_id": int(existing["line_id"]),
                "quantity": new_qty,
                "venue_id": venue.pk,
                "item_name": menu_item.name,
            }

    line_id = int(state["next_line_id"])
    state["next_line_id"] = line_id + 1
    state["items"].append(
        {
            "line_id": line_id,
            "menu_item_id": menu_item.pk,
            "modifier_ids": valid_mod_ids,
            "config_key": config_key,
            "quantity": valid_qty,
        }
    )
    _save_state(session, state)
    return {
        "line_id": line_id,
        "quantity": valid_qty,
        "venue_id": venue.pk,
        "item_name": menu_item.name,
    }


def update_guest_cart_item(session: Any, *, line_id: int, quantity: int) -> dict[str, Any] | None:
    """Update quantity of a guest cart line (0 removes the line)."""
    if isinstance(quantity, bool) or not isinstance(quantity, int):
        raise ValidationFailed("Кількість позиції має бути цілим числом.")
    state = _load_state(session)
    for idx, entry in enumerate(state["items"]):
        if int(entry.get("line_id") or 0) == line_id:
            if quantity == 0:
                state["items"].pop(idx)
                if not state["items"]:
                    state["venue_id"] = None
                _save_state(session, state)
                return None
            valid_qty = validate_quantity(quantity)
            entry["quantity"] = valid_qty
            _save_state(session, state)
            return entry
    raise ValidationFailed("Позицію в кошику не знайдено.")


def remove_guest_cart_item(session: Any, *, line_id: int) -> None:
    """Remove a single line from the guest cart."""
    state = _load_state(session)
    new_items = [e for e in state["items"] if int(e.get("line_id") or 0) != line_id]
    if len(new_items) == len(state["items"]):
        raise ValidationFailed("Позицію в кошику не знайдено.")
    state["items"] = new_items
    if not state["items"]:
        state["venue_id"] = None
    _save_state(session, state)


def clear_guest_cart(session: Any) -> None:
    """Clear the anonymous guest session cart."""
    session.pop(GUEST_CART_SESSION_KEY, None)
    session.modified = True


def build_guest_cart_summary(session: Any) -> CartSummary:
    """Compute live server-side CartSummary for an anonymous guest cart."""
    state = _load_state(session)
    raw_items = state["items"]
    venue = (
        Venue.objects.select_related("category", "owner")
        .prefetch_related("working_hours")
        .filter(pk=state["venue_id"])
        .first()
        if state["venue_id"]
        else None
    )
    if not raw_items or venue is None:
        return CartSummary(
            cart=None,  # type: ignore[arg-type]
            venue=None,
            lines=(),
            items_count=0,
            items_total=MONEY_ZERO,
            has_issues=False,
            min_order_amount=MONEY_ZERO,
            min_order_shortfall=MONEY_ZERO,
        )

    item_ids = [int(e["menu_item_id"]) for e in raw_items]
    mod_ids = [int(mid) for e in raw_items for mid in (e.get("modifier_ids") or [])]

    items_map = {
        mi.pk: mi
        for mi in MenuItem.objects.filter(pk__in=item_ids).select_related("section")
    }
    mods_map = {
        m.pk: m
        for m in Modifier.objects.filter(pk__in=mod_ids).select_related("group")
    }

    display_lines: list[CartDisplayLine] = []
    items_count = 0
    items_total = MONEY_ZERO
    has_issues = False

    for entry in raw_items:
        menu_item = items_map.get(int(entry["menu_item_id"]))
        if menu_item is None:
            has_issues = True
            continue
        selected_mods = [
            mods_map[int(mid)]
            for mid in (entry.get("modifier_ids") or [])
            if int(mid) in mods_map
        ]
        qty = int(entry.get("quantity") or 1)

        issue: str | None = None
        if len(selected_mods) != len(entry.get("modifier_ids") or []):
            issue = "Один із обраних модифікаторів більше не існує."
        else:
            try:
                validate_modifier_selection(menu_item, selected_mods)
            except DomainError as exc:
                issue = exc.message

        if issue:
            has_issues = True

        base_price = q2(menu_item.price)
        modifiers_price = q2(sum((m.price_delta for m in selected_mods), MONEY_ZERO))
        unit_price = q2(base_price + modifiers_price)
        line_total = q2(unit_price * qty)

        proxy = GuestCartItemProxy(
            pk=int(entry["line_id"]),
            menu_item=menu_item,
            quantity=qty,
        )
        display_lines.append(
            CartDisplayLine(
                cart_item=proxy,  # type: ignore[arg-type]
                modifiers=tuple(selected_mods),
                base_price=base_price,
                modifiers_price=modifiers_price,
                unit_price=unit_price,
                line_total=line_total,
                issue=issue,
            )
        )
        items_count += qty
        items_total = q2(items_total + line_total)

    min_order_amount = venue.get_effective_min_order_amount()
    min_order_shortfall = (
        q2(min_order_amount - items_total)
        if min_order_amount > MONEY_ZERO and items_total < min_order_amount
        else MONEY_ZERO
    )

    return CartSummary(
        cart=None,  # type: ignore[arg-type]
        venue=venue,
        lines=tuple(display_lines),
        items_count=items_count,
        items_total=items_total,
        has_issues=has_issues,
        min_order_amount=min_order_amount,
        min_order_shortfall=min_order_shortfall,
    )


def merge_guest_cart_into_user_cart(session: Any, user: User) -> int:
    """Transfer anonymous guest cart lines into an authenticated client's DB Cart.

    Returns the count of successfully transferred lines and clears the guest cart.
    """
    if not user.is_authenticated or user.role != UserRole.CLIENT:
        return 0
    state = _load_state(session)
    raw_items = state.get("items") or []
    if not raw_items:
        return 0

    merged = 0
    for entry in raw_items:
        try:
            add_to_cart(
                user,
                menu_item_id=int(entry["menu_item_id"]),
                modifier_ids=entry.get("modifier_ids") or [],
                quantity=int(entry.get("quantity") or 1),
                replace_venue=(merged == 0),
            )
            merged += 1
        except DomainError:
            # Skip items that went out of stock or changed rules since guest added them.
            continue

    clear_guest_cart(session)
    return merged
