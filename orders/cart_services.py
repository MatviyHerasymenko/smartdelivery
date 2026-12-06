"""Service layer for the persistent server-side shopping cart (02_DB_SCHEMA.md §5 & §10.1)."""

from __future__ import annotations

from collections.abc import Iterable

from django.db import transaction
from django.db.models import Prefetch

from accounts.models import ClientProfile, User, UserRole
from catalog.models import MenuItem, Modifier
from core.exceptions import CartVenueConflict, DomainError, ValidationFailed
from orders.constants import MAX_ITEM_QUANTITY
from orders.models import Cart, CartItem, CartItemModifier
from orders.pricing import validate_modifier_selection, validate_quantity


def _assert_client_user(client: User) -> None:
    if not client.is_authenticated or not client.is_active or client.role != UserRole.CLIENT:
        raise DomainError(
            "Кошик доступний лише для активних клієнтів.",
            code="forbidden",
            http_status=403,
        )


def _lock_client_and_cart(client: User) -> Cart:
    """Acquire locks in the global lock order: ClientProfile -> Cart (02_DB_SCHEMA.md §9.5)."""
    ClientProfile.objects.get_or_create(user=client)
    ClientProfile.objects.select_for_update().get(pk=client.pk)
    cart, _ = Cart.objects.get_or_create(client=client)
    return (
        Cart.objects.select_for_update(of=("self",))
        .select_related("venue")
        .get(pk=cart.pk)
    )


def make_configuration_key(modifier_ids: Iterable[int]) -> str:
    """Build canonical configuration key from modifier IDs regardless of selection order.

    Example: `[12, 3, 7, 3]` -> `"3-7-12"`, `[]` -> `""`.
    Enforces merging identical modifier sets into a single CartItem row while keeping
    different configurations separate (`UNIQUE (cart_id, menu_item_id, configuration_key)`).
    """
    unique_sorted = sorted({int(mid) for mid in modifier_ids})
    return "-".join(str(mid) for mid in unique_sorted)


def get_or_create_cart(client: User) -> Cart:
    """Return the client's persistent DB cart, creating it if absent.

    Also clears stale `Cart.venue` if all items were removed via cascade deletion.
    """
    _assert_client_user(client)
    cart, _ = Cart.objects.select_related("venue").get_or_create(client=client)
    if cart.venue_id is not None and not cart.items.exists():
        cart.venue = None
        cart.save(update_fields=["venue", "updated_at"])
    return cart


def _parse_modifier_ids(raw_ids: Iterable[int | str] | None) -> list[int]:
    if raw_ids is None:
        return []
    parsed: list[int] = []
    for raw in raw_ids:
        if isinstance(raw, bool):
            raise ValidationFailed("Некоректний ідентифікатор модифікатора.")
        try:
            mid = int(raw)
        except (TypeError, ValueError) as exc:
            raise ValidationFailed("Некоректний ідентифікатор модифікатора.") from exc
        if mid <= 0:
            raise ValidationFailed("Некоректний ідентифікатор модифікатора.")
        parsed.append(mid)
    return sorted(set(parsed))


@transaction.atomic
def add_to_cart(
    client: User,
    *,
    menu_item_id: int,
    modifier_ids: Iterable[int | str] = (),
    quantity: int = 1,
    replace_venue: bool = False,
) -> CartItem:
    """Add a menu item with validated modifiers into the client's server-side cart.

    - Enforces single-venue cart context: if the cart already contains items from
      another venue and `replace_venue=False`, raises `CartVenueConflict` (HTTP 409).
    - With `replace_venue=True`, clears the previous venue's items and switches context.
    - Merges items with the same `(menu_item, configuration_key)` by incrementing quantity.
    """
    _assert_client_user(client)
    valid_qty = validate_quantity(quantity)
    parsed_mod_ids = _parse_modifier_ids(modifier_ids)

    cart = _lock_client_and_cart(client)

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

    # Check single-venue cart context (reset stale venue if cart has no items).
    has_existing_items = cart.items.exists()
    if not has_existing_items and cart.venue_id is not None:
        cart.venue = None

    if cart.venue_id is not None and cart.venue_id != venue.pk:
        if not replace_venue:
            current_venue_name = cart.venue.name if cart.venue else "іншого закладу"
            raise CartVenueConflict(
                f"У кошику вже є позиції із закладу «{current_venue_name}». "
                f"Очистити кошик і додати позицію із «{venue.name}»?",
                details={
                    "current_venue_id": cart.venue_id,
                    "current_venue_name": current_venue_name,
                    "new_venue_id": venue.pk,
                    "new_venue_name": venue.name,
                },
            )
        cart.items.all().delete()
        cart.venue = venue
        cart.save(update_fields=["venue", "updated_at"])
    elif cart.venue_id is None:
        cart.venue = venue
        cart.save(update_fields=["venue", "updated_at"])

    existing_item = CartItem.objects.filter(
        cart=cart,
        menu_item=menu_item,
        configuration_key=config_key,
    ).first()

    if existing_item is not None:
        new_quantity = existing_item.quantity + valid_qty
        if new_quantity > MAX_ITEM_QUANTITY:
            raise ValidationFailed(
                f"Максимальна кількість однієї позиції в кошику — {MAX_ITEM_QUANTITY}."
            )
        existing_item.quantity = new_quantity
        existing_item.save(update_fields=["quantity", "updated_at"])
        cart.save(update_fields=["updated_at"])
        return existing_item

    cart_item = CartItem.objects.create(
        cart=cart,
        menu_item=menu_item,
        quantity=valid_qty,
        configuration_key=config_key,
    )
    if valid_modifiers:
        CartItemModifier.objects.bulk_create(
            [
                CartItemModifier(cart_item=cart_item, modifier=mod)
                for mod in valid_modifiers
            ]
        )
    cart.save(update_fields=["updated_at"])
    return cart_item


@transaction.atomic
def update_cart_item_quantity(
    client: User,
    *,
    cart_item_id: int,
    quantity: int,
) -> CartItem | None:
    """Update quantity of a cart item; setting quantity=0 removes the item."""
    _assert_client_user(client)
    if isinstance(quantity, bool) or not isinstance(quantity, int):
        raise ValidationFailed("Кількість позиції має бути цілим числом.")

    cart = _lock_client_and_cart(client)
    cart_item = CartItem.objects.filter(pk=cart_item_id, cart=cart).first()
    if cart_item is None:
        raise ValidationFailed("Позицію в кошику не знайдено.")

    if quantity == 0:
        cart_item.delete()
        if not cart.items.exists():
            cart.venue = None
            cart.save(update_fields=["venue", "updated_at"])
        else:
            cart.save(update_fields=["updated_at"])
        return None

    valid_qty = validate_quantity(quantity)
    cart_item.quantity = valid_qty
    cart_item.save(update_fields=["quantity", "updated_at"])
    cart.save(update_fields=["updated_at"])
    return cart_item


@transaction.atomic
def remove_cart_item(client: User, *, cart_item_id: int) -> Cart:
    """Remove a single line from the client's cart; clears Cart.venue when empty."""
    _assert_client_user(client)
    cart = _lock_client_and_cart(client)
    cart_item = CartItem.objects.filter(pk=cart_item_id, cart=cart).first()
    if cart_item is None:
        raise ValidationFailed("Позицію в кошику не знайдено.")

    cart_item.delete()
    if not cart.items.exists():
        cart.venue = None
        cart.save(update_fields=["venue", "updated_at"])
    else:
        cart.save(update_fields=["updated_at"])
    return cart


@transaction.atomic
def clear_cart(client: User) -> Cart:
    """Remove all items from the client's cart and reset Cart.venue to NULL."""
    _assert_client_user(client)
    cart = _lock_client_and_cart(client)
    cart.items.all().delete()
    cart.venue = None
    cart.save(update_fields=["venue", "updated_at"])
    return cart


@transaction.atomic
def reorder_to_cart(client: User, *, order_id: int) -> dict:
    """Copy available items from a previous client order into the client's cart (Б1).

    Gracefully skips items or modifiers that were deleted or placed into the stop-list,
    reporting their names in `skipped_items`.
    """
    from orders.models import Order, OrderItem

    _assert_client_user(client)
    items_qs = OrderItem.objects.prefetch_related("modifiers").order_by("id")
    order = (
        Order.objects.select_related("venue", "venue__owner", "venue__category")
        .prefetch_related(Prefetch("items", queryset=items_qs))
        .filter(pk=order_id)
        .first()
    )
    if order is None:
        raise DomainError("Замовлення не знайдено.", code="not_found", http_status=404)
    if order.client_id != client.pk:
        raise DomainError(
            "Ви можете повторювати лише власні замовлення.",
            code="forbidden",
            http_status=403,
        )

    venue = order.venue
    if (
        not venue.is_active
        or not venue.owner.is_active
        or not venue.owner.is_verified
        or not venue.category.is_active
    ):
        raise ValidationFailed(
            f"Заклад «{venue.name}» наразі недоступний у каталозі — повторити замовлення неможливо."
        )

    clear_cart(client)
    added_count = 0
    skipped_items: list[str] = []

    for order_item in order.items.all():
        if not order_item.menu_item_id:
            skipped_items.append(order_item.item_name)
            continue
        menu_item = MenuItem.objects.filter(
            pk=order_item.menu_item_id,
            section__venue=venue,
        ).first()
        if menu_item is None or not menu_item.is_available:
            skipped_items.append(order_item.item_name)
            continue

        available_mod_ids = list(
            Modifier.objects.filter(
                pk__in=[m.modifier_id for m in order_item.modifiers.all() if m.modifier_id],
                is_available=True,
            ).values_list("pk", flat=True)
        )
        try:
            add_to_cart(
                client,
                menu_item_id=menu_item.pk,
                modifier_ids=available_mod_ids,
                quantity=order_item.quantity,
                replace_venue=True,
            )
            added_count += 1
        except DomainError:
            skipped_items.append(order_item.item_name)

    if added_count == 0:
        raise ValidationFailed(
            "Жодна позиція з попереднього замовлення зараз недоступна для додавання в кошик."
        )

    return {
        "added_count": added_count,
        "skipped_items": skipped_items,
        "venue_name": venue.name,
    }
