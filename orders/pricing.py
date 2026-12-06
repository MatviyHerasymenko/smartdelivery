"""Server-side pricing, modifier validation, delivery fee calculation, and checkout quoting.

All monetary calculations are executed strictly on the server using Decimal and
ROUND_HALF_UP to 0.01 (`core.money.q2`). Client-submitted prices are never trusted.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

from django.db.models import Prefetch
from django.utils import timezone

from catalog.models import MenuItem, Modifier, ModifierGroup, ModifierSelectionType, Venue
from catalog.schedule import is_open_at
from core.exceptions import ValidationFailed
from core.geo import haversine_km, validate_coordinates
from core.models import PlatformSettings
from core.money import MONEY_ZERO, q2
from orders.constants import MAX_ITEM_QUANTITY, MIN_ITEM_QUANTITY
from orders.models import Cart, CartItem, CartItemModifier

_COORD_QUANT = Decimal("0.000001")


@dataclass(frozen=True)
class PricedCartItem:
    """Server-computed pricing breakdown for a single cart/order line."""

    cart_item_id: int | None
    menu_item: MenuItem
    modifiers: tuple[Modifier, ...]
    quantity: int
    base_price: Decimal
    modifiers_price: Decimal
    unit_price: Decimal
    line_total: Decimal
    configuration_key: str = ""


@dataclass(frozen=True)
class CheckoutQuote:
    """Complete server-side checkout quote with deterministic SHA-256 fingerprint."""

    venue: Venue
    lines: tuple[PricedCartItem, ...]
    delivery_lat: Decimal
    delivery_lng: Decimal
    delivery_address_text: str
    distance_km: Decimal
    delivery_base_fee: Decimal
    delivery_fee_per_km: Decimal
    delivery_fee: Decimal
    items_total: Decimal
    total: Decimal
    commission_percent: Decimal
    fingerprint: str


@dataclass(frozen=True)
class CartDisplayLine:
    """Display model for /cart/ supporting graceful stop-list & rule issue reporting."""

    cart_item: CartItem
    modifiers: tuple[Modifier, ...]
    base_price: Decimal
    modifiers_price: Decimal
    unit_price: Decimal
    line_total: Decimal
    issue: str | None = None


@dataclass(frozen=True)
class CartSummary:
    """Server-calculated summary of a client's cart for the cart UI."""

    cart: Cart
    venue: Venue | None
    lines: tuple[CartDisplayLine, ...]
    items_count: int
    items_total: Decimal
    has_issues: bool
    min_order_amount: Decimal = MONEY_ZERO
    min_order_shortfall: Decimal = MONEY_ZERO


def _quantize_coord(value: Decimal) -> Decimal:
    return value.quantize(_COORD_QUANT, rounding=ROUND_HALF_UP)


def validate_quantity(quantity: int) -> int:
    """Ensure item quantity is an integer within [MIN_ITEM_QUANTITY, MAX_ITEM_QUANTITY]."""
    if isinstance(quantity, bool) or not isinstance(quantity, int):
        raise ValidationFailed("Кількість позиції має бути цілим числом.")
    if quantity < MIN_ITEM_QUANTITY or quantity > MAX_ITEM_QUANTITY:
        raise ValidationFailed(
            f"Кількість позиції повинна бути від {MIN_ITEM_QUANTITY} до {MAX_ITEM_QUANTITY}."
        )
    return quantity


def validate_modifier_selection(
    menu_item: MenuItem,
    selected_modifiers: Iterable[Modifier],
) -> list[Modifier]:
    """Validate menu item availability and modifier rules (02_DB_SCHEMA.md §4.6 & §10.1).

    Checks enforced strictly on the server:
    1. Menu item is available (not in stop-list).
    2. Every selected modifier belongs to a ModifierGroup of THIS MenuItem.
    3. Every selected modifier is available (not in stop-list).
    4. For every ModifierGroup of this MenuItem:
       - `single` group: at most 1 modifier selected;
       - `is_required=True` group: at least 1 modifier selected.

    Returns deduplicated modifiers ordered canonically by group and modifier sort_order/id.
    """
    if not menu_item.is_available:
        raise ValidationFailed(
            f"Позиція «{menu_item.name}» наразі недоступна (стоп-лист)."
        )

    # Load all modifier groups belonging to this menu item with their modifiers (for A3 guard).
    groups = list(
        ModifierGroup.objects.filter(menu_item_id=menu_item.pk)
        .prefetch_related("modifiers")
        .order_by("sort_order", "id")
    )
    groups_by_id = {group.pk: group for group in groups}

    # Guard (A3): if a required modifier group has zero available options, the item cannot be ordered.
    for group in groups:
        if group.is_required and not any(m.is_available for m in group.modifiers.all()):
            raise ValidationFailed(
                f"Позиція «{menu_item.name}» тимчасово недоступна: "
                f"у обов'язковій групі «{group.name}» немає доступних варіантів."
            )

    # Deduplicate modifiers by PK while checking ownership and stop-list status.
    unique_modifiers: dict[int, Modifier] = {}
    selected_by_group: dict[int, list[Modifier]] = {gid: [] for gid in groups_by_id}

    for modifier in selected_modifiers:
        if modifier.pk in unique_modifiers:
            continue
        if modifier.group_id not in groups_by_id:
            raise ValidationFailed(
                f"Модифікатор «{modifier.name}» не належить до позиції «{menu_item.name}»."
            )
        if not modifier.is_available:
            raise ValidationFailed(
                f"Модифікатор «{modifier.name}» наразі недоступний (стоп-лист)."
            )
        unique_modifiers[modifier.pk] = modifier
        selected_by_group[modifier.group_id].append(modifier)

    # Validate single-choice and required-group cardinalities.
    for group in groups:
        chosen = selected_by_group[group.pk]
        if group.selection_type == ModifierSelectionType.SINGLE and len(chosen) > 1:
            raise ValidationFailed(
                f"У групі «{group.name}» можна обрати не більше одного варіанту."
            )
        if group.is_required and len(chosen) < 1:
            raise ValidationFailed(
                f"Оберіть обов'язковий варіант у групі «{group.name}» для «{menu_item.name}»."
            )

    # Sort canonically for deterministic UI rendering and snapshot creation.
    return sorted(
        unique_modifiers.values(),
        key=lambda mod: (
            groups_by_id[mod.group_id].sort_order,
            mod.group_id,
            mod.sort_order,
            mod.pk,
        ),
    )


def price_cart_item(
    menu_item: MenuItem,
    modifiers: Iterable[Modifier],
    quantity: int,
    *,
    cart_item_id: int | None = None,
    configuration_key: str = "",
) -> PricedCartItem:
    """Validate and calculate server-side unit and line totals for a menu item.

    Formula:
        modifiers_price = sum(modifier.price_delta)
        unit_price = base_price + modifiers_price
        line_total = unit_price * quantity
    All intermediate values are quantized to 0.01 via ROUND_HALF_UP.
    """
    valid_qty = validate_quantity(quantity)
    valid_modifiers = validate_modifier_selection(menu_item, modifiers)

    base_price = q2(menu_item.price)
    modifiers_price = q2(
        sum((q2(mod.price_delta) for mod in valid_modifiers), MONEY_ZERO)
    )
    unit_price = q2(base_price + modifiers_price)
    line_total = q2(unit_price * valid_qty)

    return PricedCartItem(
        cart_item_id=cart_item_id,
        menu_item=menu_item,
        modifiers=tuple(valid_modifiers),
        quantity=valid_qty,
        base_price=base_price,
        modifiers_price=modifiers_price,
        unit_price=unit_price,
        line_total=line_total,
        configuration_key=configuration_key,
    )


def calculate_delivery_fee(
    distance_km: Decimal,
    *,
    delivery_base_fee: Decimal,
    delivery_fee_per_km: Decimal,
) -> Decimal:
    """Calculate delivery fee strictly matching DB CHECK `orders_order_delivery_fee_formula`.

    Formula (03_FSM_AND_FINANCE.md §6.1):
        delivery_fee = round_half_up(delivery_base_fee + delivery_fee_per_km * distance_km, 0.01)

    Because all operands are non-negative Decimals, Python's ROUND_HALF_UP matches
    PostgreSQL's `ROUND(numeric, 2)` (half away from zero) identically.
    """
    base = q2(delivery_base_fee)
    per_km = q2(delivery_fee_per_km)
    if base < MONEY_ZERO or per_km < MONEY_ZERO or distance_km < MONEY_ZERO:
        raise ValidationFailed("Параметри розрахунку доставки не можуть бути від'ємними.")
    return q2(base + per_km * distance_km)


def compute_quote_fingerprint(
    *,
    venue_id: int,
    delivery_lat: Decimal,
    delivery_lng: Decimal,
    distance_km: Decimal,
    delivery_base_fee: Decimal,
    delivery_fee_per_km: Decimal,
    delivery_fee: Decimal,
    items_total: Decimal,
    total: Decimal,
    commission_percent: Decimal,
    lines: Iterable[PricedCartItem],
) -> str:
    """Compute a deterministic SHA-256 hex digest of the checkout quote.

    Any change to menu item prices, modifier deltas, item/modifier names,
    quantities, venue commission, delivery tariff, or delivery coordinates alters
    this fingerprint so checkout POST can detect drift and request reconfirmation.
    """
    canonical_lines = sorted(
        (
            {
                "menu_item_id": line.menu_item.pk,
                "configuration_key": line.configuration_key,
                "item_name": line.menu_item.name,
                "base_price": str(line.base_price),
                "modifiers_price": str(line.modifiers_price),
                "unit_price": str(line.unit_price),
                "quantity": line.quantity,
                "line_total": str(line.line_total),
                "modifiers": [
                    {
                        "id": mod.pk,
                        "group_name": mod.group.name,
                        "name": mod.name,
                        "price_delta": str(q2(mod.price_delta)),
                    }
                    for mod in sorted(line.modifiers, key=lambda m: m.pk)
                ],
            }
            for line in lines
        ),
        key=lambda item: (item["menu_item_id"], item["configuration_key"]),
    )

    payload = {
        "venue_id": venue_id,
        "delivery_lat": str(delivery_lat),
        "delivery_lng": str(delivery_lng),
        "distance_km": str(distance_km),
        "delivery_base_fee": str(delivery_base_fee),
        "delivery_fee_per_km": str(delivery_fee_per_km),
        "delivery_fee": str(delivery_fee),
        "items_total": str(items_total),
        "total": str(total),
        "commission_percent": str(commission_percent),
        "lines": canonical_lines,
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _load_cart_items_for_pricing(cart: Cart) -> list[CartItem]:
    """Fetch cart items with menu items and selected modifiers cleanly prefetched."""
    selected_mods_qs = CartItemModifier.objects.select_related(
        "modifier",
        "modifier__group",
    ).order_by("modifier__group__sort_order", "modifier__group_id", "modifier__sort_order", "modifier_id")
    return list(
        CartItem.objects.filter(cart=cart)
        .select_related("menu_item", "menu_item__section")
        .prefetch_related(Prefetch("selected_modifiers", queryset=selected_mods_qs))
        .order_by("created_at", "id")
    )


def build_checkout_quote(
    cart: Cart,
    *,
    delivery_lat: Decimal | str | int | float,
    delivery_lng: Decimal | str | int | float,
    delivery_address_text: str = "",
    platform_settings: PlatformSettings | None = None,
    now: datetime | None = None,
) -> CheckoutQuote:
    """Build and fully validate a live checkout quote from the client's server-side cart.

    Verifies:
    - cart is non-empty and linked to an active, verified, visible venue;
    - venue is currently open in Europe/Kyiv (including overnight/24-7 schedules & pause);
    - delivery coordinates are valid WGS 84 and within `max_delivery_distance_km`;
    - every cart item and selected modifier is available (not in stop-list) and valid;
    - total item sum is strictly positive (`items_total > 0`).
    """
    cart_items = _load_cart_items_for_pricing(cart)
    if not cart_items or cart.venue_id is None:
        raise ValidationFailed("Кошик порожній. Додайте позиції перед оформленням.")

    venue = (
        Venue.objects.filter(pk=cart.venue_id)
        .select_related("owner", "category")
        .prefetch_related("working_hours")
        .first()
    )
    if (
        venue is None
        or not venue.is_active
        or not venue.owner.is_active
        or not venue.owner.is_verified
        or not venue.category.is_active
    ):
        raise ValidationFailed("Обраний заклад наразі недоступний для замовлень.")

    moment = now if now is not None else timezone.now()
    if not is_open_at(venue, moment):
        raise ValidationFailed(
            f"Заклад «{venue.name}» зараз зачинено і не приймає замовлення."
        )

    lat_dec, lng_dec = validate_coordinates(delivery_lat, delivery_lng)
    lat_q = _quantize_coord(lat_dec)
    lng_q = _quantize_coord(lng_dec)

    settings_obj = (
        platform_settings if platform_settings is not None else PlatformSettings.load()
    )
    distance_km = haversine_km(venue.latitude, venue.longitude, lat_q, lng_q)
    if distance_km > settings_obj.max_delivery_distance_km:
        raise ValidationFailed(
            f"Відстань доставки ({distance_km} км) перевищує максимально допустиму "
            f"({settings_obj.max_delivery_distance_km} км)."
        )

    priced_lines: list[PricedCartItem] = []
    for cart_item in cart_items:
        if cart_item.menu_item.section.venue_id != venue.pk:
            raise ValidationFailed(
                "У кошику виявлено позицію, яка не належить обраному закладу."
            )
        selected_mods = [link.modifier for link in cart_item.selected_modifiers.all()]
        priced_lines.append(
            price_cart_item(
                cart_item.menu_item,
                selected_mods,
                cart_item.quantity,
                cart_item_id=cart_item.pk,
                configuration_key=cart_item.configuration_key,
            )
        )

    items_total = q2(sum((line.line_total for line in priced_lines), MONEY_ZERO))
    if items_total <= MONEY_ZERO:
        raise ValidationFailed(
            "Сума товарів у замовленні повинна бути більшою за 0.00 грн."
        )

    # Guard (C6): minimum order amount check (strictly items_total, excluding delivery_fee).
    min_order_amount = q2(venue.get_effective_min_order_amount(settings_obj))
    if min_order_amount > MONEY_ZERO and items_total < min_order_amount:
        shortfall = q2(min_order_amount - items_total)
        raise ValidationFailed(
            f"Мінімальна сума замовлення у закладі «{venue.name}» — {min_order_amount:.2f} грн "
            f"(додайте позицій ще на {shortfall:.2f} грн, без урахування доставки)."
        )

    delivery_base_fee = q2(settings_obj.delivery_base_fee)
    delivery_fee_per_km = q2(settings_obj.delivery_fee_per_km)
    delivery_fee = calculate_delivery_fee(
        distance_km,
        delivery_base_fee=delivery_base_fee,
        delivery_fee_per_km=delivery_fee_per_km,
    )
    total = q2(items_total + delivery_fee)

    commission_percent = q2(
        venue.commission_percent_override
        if venue.commission_percent_override is not None
        else settings_obj.commission_percent
    )

    fingerprint = compute_quote_fingerprint(
        venue_id=venue.pk,
        delivery_lat=lat_q,
        delivery_lng=lng_q,
        distance_km=distance_km,
        delivery_base_fee=delivery_base_fee,
        delivery_fee_per_km=delivery_fee_per_km,
        delivery_fee=delivery_fee,
        items_total=items_total,
        total=total,
        commission_percent=commission_percent,
        lines=priced_lines,
    )

    return CheckoutQuote(
        venue=venue,
        lines=tuple(priced_lines),
        delivery_lat=lat_q,
        delivery_lng=lng_q,
        delivery_address_text=(delivery_address_text or "").strip(),
        distance_km=distance_km,
        delivery_base_fee=delivery_base_fee,
        delivery_fee_per_km=delivery_fee_per_km,
        delivery_fee=delivery_fee,
        items_total=items_total,
        total=total,
        commission_percent=commission_percent,
        fingerprint=fingerprint,
    )


def build_cart_summary(cart: Cart) -> CartSummary:
    """Build a display summary for /cart/ without failing on stop-list items.

    If a menu item or modifier was placed into stop-list after being added to the cart,
    the line is flagged with `issue` so the client can see why and remove/adjust it.
    """
    cart_items = _load_cart_items_for_pricing(cart)
    if not cart_items:
        return CartSummary(
            cart=cart,
            venue=None,
            lines=(),
            items_count=0,
            items_total=MONEY_ZERO,
            has_issues=False,
        )

    venue = (
        Venue.objects.filter(pk=cart.venue_id)
        .select_related("category", "owner")
        .prefetch_related("working_hours")
        .first()
        if cart.venue_id
        else None
    )

    display_lines: list[CartDisplayLine] = []
    items_total = MONEY_ZERO
    items_count = 0
    has_issues = False

    for cart_item in cart_items:
        selected_mods = tuple(link.modifier for link in cart_item.selected_modifiers.all())
        base_price = q2(cart_item.menu_item.price)
        modifiers_price = q2(
            sum((q2(mod.price_delta) for mod in selected_mods), MONEY_ZERO)
        )
        unit_price = q2(base_price + modifiers_price)
        line_total = q2(unit_price * cart_item.quantity)

        issue: str | None = None
        try:
            validate_modifier_selection(cart_item.menu_item, selected_mods)
        except ValidationFailed as exc:
            issue = exc.message
            has_issues = True

        items_total = q2(items_total + line_total)
        items_count += cart_item.quantity
        display_lines.append(
            CartDisplayLine(
                cart_item=cart_item,
                modifiers=selected_mods,
                base_price=base_price,
                modifiers_price=modifiers_price,
                unit_price=unit_price,
                line_total=line_total,
                issue=issue,
            )
        )

    min_order_amount = MONEY_ZERO
    min_order_shortfall = MONEY_ZERO
    if venue is not None:
        min_order_amount = q2(venue.get_effective_min_order_amount())
        if min_order_amount > MONEY_ZERO and items_total < min_order_amount:
            min_order_shortfall = q2(min_order_amount - items_total)

    return CartSummary(
        cart=cart,
        venue=venue,
        lines=tuple(display_lines),
        items_count=items_count,
        items_total=items_total,
        has_issues=has_issues,
        min_order_amount=min_order_amount,
        min_order_shortfall=min_order_shortfall,
    )
