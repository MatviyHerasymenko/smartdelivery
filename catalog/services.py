"""Transactional service layer for venue profiles, schedules, menu, modifiers, and stop-list."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction

from accounts.models import User, UserRole
from catalog.models import (
    MenuItem,
    MenuSection,
    Modifier,
    ModifierGroup,
    ModifierSelectionType,
    Venue,
    VenueCategory,
    Weekday,
    WorkingHours,
    WorkingHoursMode,
)
from catalog.schedule import create_default_working_hours
from core.exceptions import DomainError, ValidationFailed
from core.geo import validate_coordinates
from core.money import MAX_MONEY_AMOUNT, MONEY_ZERO, money
from core.validators import validate_image_file, validate_ua_phone

_UNSET = object()
_COORD_QUANT = Decimal("0.000001")
_PERCENT_QUANT = Decimal("0.01")


def _assert_can_manage_venue(venue: Venue, actor: User) -> None:
    """Allow venue mutations only to its active verified owner or an active admin."""
    if not actor.is_active:
        raise DomainError(
            "Обліковий запис деактивовано.",
            code="account_inactive",
            http_status=403,
        )
    if actor.role == UserRole.ADMIN and actor.is_staff:
        return
    if actor.role == UserRole.PARTNER and actor.is_verified and venue.owner_id == actor.pk:
        return
    raise DomainError(
        "Недостатньо прав для керування цим закладом.",
        code="forbidden",
        http_status=403,
    )


def _assert_admin_actor(actor: User) -> None:
    if not actor.is_active or not actor.is_staff or actor.role != UserRole.ADMIN:
        raise DomainError(
            "Тільки активний адміністратор може виконувати цю дію.",
            code="forbidden",
            http_status=403,
        )


def _clean_required_text(value: str, *, field_label: str, max_length: int) -> str:
    cleaned = (value or "").strip()
    if not cleaned:
        raise ValidationFailed(f"Поле «{field_label}» є обов'язковим.")
    if len(cleaned) > max_length:
        raise ValidationFailed(
            f"Поле «{field_label}» не повинно перевищувати {max_length} символів."
        )
    return cleaned


def _validate_venue_phone(phone: str) -> str:
    cleaned = (phone or "").strip()
    try:
        validate_ua_phone(cleaned)
    except DjangoValidationError as exc:
        raise ValidationFailed(exc.messages[0]) from exc
    return cleaned


def _validate_coords_quantized(latitude: Any, longitude: Any) -> tuple[Decimal, Decimal]:
    lat_dec, lng_dec = validate_coordinates(latitude, longitude)
    return (
        lat_dec.quantize(_COORD_QUANT, rounding=ROUND_HALF_UP),
        lng_dec.quantize(_COORD_QUANT, rounding=ROUND_HALF_UP),
    )


def _validate_image(image_file: Any) -> None:
    try:
        validate_image_file(image_file)
    except DjangoValidationError as exc:
        raise ValidationFailed(exc.messages[0]) from exc


def _validate_non_negative_price(value: Any, *, field_label: str) -> Decimal:
    try:
        amount = money(value)
    except (TypeError, ValueError, ValidationFailed) as exc:
        raise ValidationFailed(f"Некоректне значення поля «{field_label}».") from exc
    if amount < MONEY_ZERO:
        raise ValidationFailed(f"Поле «{field_label}» не може бути від'ємним.")
    if amount > MAX_MONEY_AMOUNT:
        raise ValidationFailed(
            f"Поле «{field_label}» не може перевищувати {MAX_MONEY_AMOUNT} грн."
        )
    return amount


def _validate_sort_order(sort_order: int) -> int:
    if isinstance(sort_order, bool) or not isinstance(sort_order, int) or sort_order < 0 or sort_order > 32767:
        raise ValidationFailed("Порядок сортування має бути цілим числом від 0 до 32767.")
    return sort_order


@transaction.atomic
def create_venue_for_partner(owner: User, venue_data: dict[str, Any]) -> Venue:
    """Create a Venue and 7 default WorkingHours rows for a partner user.

    Designed to be called directly or via `accounts.services.register_partner`
    within the same atomic registration transaction.
    """
    if owner.role != UserRole.PARTNER:
        raise ValidationFailed("Заклад може належати лише користувачу з роллю партнера.")
    if Venue.objects.filter(owner=owner).exists():
        raise ValidationFailed("У цього партнера вже зареєстровано заклад.")

    category = venue_data.get("category")
    if isinstance(category, int):
        category = VenueCategory.objects.filter(pk=category, is_active=True).first()
    if not isinstance(category, VenueCategory) or not category.is_active:
        raise ValidationFailed("Оберіть активну категорію закладу.")

    name = _clean_required_text(
        str(venue_data.get("name", "")),
        field_label="Назва закладу",
        max_length=150,
    )
    description = str(venue_data.get("description", "") or "").strip()
    phone = _validate_venue_phone(str(venue_data.get("phone", "")))
    address_text = _clean_required_text(
        str(venue_data.get("address_text", "")),
        field_label="Адреса закладу",
        max_length=255,
    )
    latitude, longitude = _validate_coords_quantized(
        venue_data.get("latitude"),
        venue_data.get("longitude"),
    )

    logo = venue_data.get("logo")
    if logo:
        _validate_image(logo)

    raw_min_order = venue_data.get("min_order_amount")
    if raw_min_order is None or raw_min_order == "":
        cleaned_min_order = None
    else:
        cleaned_min_order = _validate_non_negative_price(
            raw_min_order,
            field_label="Мінімальна сума замовлення",
        )

    raw_prep = venue_data.get("default_prep_minutes")
    if raw_prep is None or raw_prep == "":
        cleaned_prep = 25
    else:
        if isinstance(raw_prep, bool):
            raise ValidationFailed("Час приготування має бути цілим числом від 5 до 240 хв.")
        try:
            cleaned_prep = int(raw_prep)
        except (TypeError, ValueError) as exc:
            raise ValidationFailed("Час приготування має бути цілим числом від 5 до 240 хв.") from exc
        if cleaned_prep < 5 or cleaned_prep > 240:
            raise ValidationFailed("Час приготування повинен бути в межах від 5 до 240 хвилин.")

    cleaned_payout = str(venue_data.get("payout_details", "") or "").strip()
    if len(cleaned_payout) > 120:
        raise ValidationFailed("Реквізити для виплат не повинні перевищувати 120 символів.")

    venue = Venue.objects.create(
        owner=owner,
        category=category,
        name=name,
        description=description,
        phone=phone,
        logo=logo or "",
        address_text=address_text,
        latitude=latitude,
        longitude=longitude,
        min_order_amount=cleaned_min_order,
        default_prep_minutes=cleaned_prep,
        payout_details=cleaned_payout,
        is_active=True,
        is_accepting_orders=True,
    )
    create_default_working_hours(venue)
    return venue


@transaction.atomic
def update_venue_profile(
    venue: Venue,
    *,
    actor: User,
    name: str,
    category: VenueCategory,
    description: str,
    phone: str,
    address_text: str,
    latitude: Any,
    longitude: Any,
    logo: Any = _UNSET,
    remove_logo: bool = False,
    min_order_amount: Any = _UNSET,
    default_prep_minutes: Any = _UNSET,
    payout_details: Any = _UNSET,
) -> Venue:
    """Update partner venue profile details, coordinates, operational defaults, and optional logo."""
    _assert_can_manage_venue(venue, actor)

    if not category.is_active and category.pk != venue.category_id:
        raise ValidationFailed("Оберіть активну категорію закладу.")

    cleaned_name = _clean_required_text(name, field_label="Назва закладу", max_length=150)
    cleaned_phone = _validate_venue_phone(phone)
    cleaned_address = _clean_required_text(
        address_text,
        field_label="Адреса закладу",
        max_length=255,
    )
    lat_q, lng_q = _validate_coords_quantized(latitude, longitude)

    locked = Venue.objects.select_for_update().get(pk=venue.pk)

    # Guard (A10): changing live venue coordinates while active orders exist would distort
    # courier pickup maps and distance expectations for orders already in progress.
    if locked.latitude != lat_q or locked.longitude != lng_q:
        from orders.constants import FINAL_STATUSES
        from orders.models import Order

        active_orders_count = (
            Order.objects.filter(venue_id=locked.pk)
            .exclude(status__in=FINAL_STATUSES)
            .count()
        )
        if active_orders_count > 0:
            raise ValidationFailed(
                f"Неможливо змінити координати закладу, поки є активні замовлення ({active_orders_count}). "
                "Дочекайтеся їх завершення."
            )

    locked.name = cleaned_name
    locked.category = category
    locked.description = (description or "").strip()
    locked.phone = cleaned_phone
    locked.address_text = cleaned_address
    locked.latitude = lat_q
    locked.longitude = lng_q
    update_fields = [
        "name",
        "category",
        "description",
        "phone",
        "address_text",
        "latitude",
        "longitude",
        "updated_at",
    ]

    if min_order_amount is not _UNSET:
        if min_order_amount is None or min_order_amount == "":
            locked.min_order_amount = None
        else:
            locked.min_order_amount = _validate_non_negative_price(
                min_order_amount,
                field_label="Мінімальна сума замовлення",
            )
        update_fields.append("min_order_amount")

    if default_prep_minutes is not _UNSET:
        if isinstance(default_prep_minutes, bool):
            raise ValidationFailed("Час приготування має бути цілим числом від 5 до 240 хв.")
        try:
            prep_val = int(default_prep_minutes)
        except (TypeError, ValueError) as exc:
            raise ValidationFailed("Час приготування має бути цілим числом від 5 до 240 хв.") from exc
        if prep_val < 5 or prep_val > 240:
            raise ValidationFailed("Час приготування повинен бути в межах від 5 до 240 хвилин.")
        locked.default_prep_minutes = prep_val
        update_fields.append("default_prep_minutes")

    if payout_details is not _UNSET:
        cleaned_payout = (payout_details or "").strip()
        if len(cleaned_payout) > 120:
            raise ValidationFailed("Реквізити для виплат не повинні перевищувати 120 символів.")
        locked.payout_details = cleaned_payout
        update_fields.append("payout_details")

    if logo is not _UNSET and logo is not None:
        _validate_image(logo)
        locked.logo = logo
        update_fields.append("logo")
    elif remove_logo:
        if locked.logo:
            locked.logo.delete(save=False)
        locked.logo = ""
        update_fields.append("logo")

    locked.save(update_fields=update_fields)
    return locked


@transaction.atomic
def update_working_hours(
    venue: Venue,
    *,
    actor: User,
    schedule_entries: Iterable[dict[str, Any]],
) -> list[WorkingHours]:
    """Validate and atomically save the 7-day working schedule for a venue."""
    _assert_can_manage_venue(venue, actor)

    Venue.objects.select_for_update().get(pk=venue.pk)
    normalized: dict[int, tuple[str, time | None, time | None]] = {}

    for entry in schedule_entries:
        weekday = entry.get("weekday")
        if weekday not in Weekday.values:
            raise ValidationFailed("Некоректний день тижня у графіку роботи.")
        if weekday in normalized:
            raise ValidationFailed("Дублювання дня тижня у графіку роботи.")

        mode = entry.get("mode")
        if mode not in WorkingHoursMode.values:
            raise ValidationFailed("Некоректний режим роботи закладу.")

        opens_at = entry.get("opens_at")
        closes_at = entry.get("closes_at")

        if mode == WorkingHoursMode.HOURS:
            if not isinstance(opens_at, time) or not isinstance(closes_at, time):
                day_name = Weekday(weekday).label
                raise ValidationFailed(
                    f"Для дня «{day_name}» вкажіть час відкриття та закриття."
                )
            if opens_at == closes_at:
                day_name = Weekday(weekday).label
                raise ValidationFailed(
                    f"Для дня «{day_name}» час відкриття і закриття не можуть збігатися "
                    "(для цілодобової роботи оберіть режим «Цілодобово»)."
                )
            normalized[weekday] = (mode, opens_at, closes_at)
        else:
            normalized[weekday] = (mode, None, None)

    if set(normalized.keys()) != set(Weekday.values):
        raise ValidationFailed("Графік роботи повинен містити всі 7 днів тижня.")

    saved: list[WorkingHours] = []
    for weekday in Weekday.values:
        mode, opens_at, closes_at = normalized[weekday]
        row, _ = WorkingHours.objects.update_or_create(
            venue=venue,
            weekday=weekday,
            defaults={
                "mode": mode,
                "opens_at": opens_at,
                "closes_at": closes_at,
            },
        )
        saved.append(row)
    return saved


@transaction.atomic
def set_accepting_orders(
    venue: Venue,
    *,
    actor: User,
    is_accepting_orders: bool,
) -> Venue:
    """Toggle manual 'temporarily closed' switch independently of working hours."""
    _assert_can_manage_venue(venue, actor)
    locked = Venue.objects.select_for_update().get(pk=venue.pk)
    locked.is_accepting_orders = bool(is_accepting_orders)
    locked.save(update_fields=["is_accepting_orders", "updated_at"])
    return locked


@transaction.atomic
def set_venue_active(venue: Venue, *, actor: User, is_active: bool) -> Venue:
    """Activate or deactivate a venue (administrator action).

    Prevents deactivating a venue that still has active non-final orders.
    """
    _assert_admin_actor(actor)
    locked = Venue.objects.select_for_update().get(pk=venue.pk)
    new_active = bool(is_active)
    if not new_active and locked.is_active:
        from orders.constants import FINAL_STATUSES
        from orders.models import Order

        active_orders = (
            Order.objects.filter(venue_id=locked.pk)
            .exclude(status__in=FINAL_STATUSES)
            .count()
        )
        if active_orders > 0:
            raise ValidationFailed(
                f"Неможливо деактивувати заклад «{locked.name}»: є активні замовлення ({active_orders}). "
                "Спочатку завершіть або скасуйте їх."
            )
    locked.is_active = new_active
    locked.save(update_fields=["is_active", "updated_at"])
    return locked


@transaction.atomic
def set_venue_commission_override(
    venue: Venue,
    *,
    actor: User,
    commission_percent_override: Decimal | str | None,
) -> Venue:
    """Set or clear an individual commission rate for a venue (administrator action)."""
    _assert_admin_actor(actor)
    if commission_percent_override is None or commission_percent_override == "":
        parsed: Decimal | None = None
    else:
        if isinstance(commission_percent_override, (bool, float)):
            raise ValidationFailed("Комісія має бути десятковим числом від 0 до 100.")
        try:
            parsed = Decimal(str(commission_percent_override)).quantize(
                _PERCENT_QUANT, rounding=ROUND_HALF_UP
            )
        except (InvalidOperation, ValueError) as exc:
            raise ValidationFailed("Некоректне значення комісії.") from exc
        if parsed < Decimal("0.00") or parsed > Decimal("100.00"):
            raise ValidationFailed("Комісія повинна бути в межах від 0.00% до 100.00%.")

    locked = Venue.objects.select_for_update().get(pk=venue.pk)
    locked.commission_percent_override = parsed
    locked.save(update_fields=["commission_percent_override", "updated_at"])
    return locked


# ---------------------------------------------------------------------------
# Menu Section CRUD
# ---------------------------------------------------------------------------


@transaction.atomic
def create_menu_section(
    venue: Venue,
    *,
    actor: User,
    name: str,
    sort_order: int = 0,
) -> MenuSection:
    _assert_can_manage_venue(venue, actor)
    cleaned_name = _clean_required_text(name, field_label="Назва розділу", max_length=100)
    cleaned_order = _validate_sort_order(sort_order)
    try:
        return MenuSection.objects.create(
            venue=venue,
            name=cleaned_name,
            sort_order=cleaned_order,
        )
    except IntegrityError as exc:
        raise ValidationFailed("Розділ меню з такою назвою вже існує.") from exc


@transaction.atomic
def update_menu_section(
    section: MenuSection,
    *,
    actor: User,
    name: str,
    sort_order: int = 0,
) -> MenuSection:
    _assert_can_manage_venue(section.venue, actor)
    cleaned_name = _clean_required_text(name, field_label="Назва розділу", max_length=100)
    cleaned_order = _validate_sort_order(sort_order)

    locked = MenuSection.objects.select_for_update().get(pk=section.pk)
    locked.name = cleaned_name
    locked.sort_order = cleaned_order
    try:
        locked.save(update_fields=["name", "sort_order"])
    except IntegrityError as exc:
        raise ValidationFailed("Розділ меню з такою назвою вже існує.") from exc
    return locked


@transaction.atomic
def delete_menu_section(section: MenuSection, *, actor: User) -> None:
    _assert_can_manage_venue(section.venue, actor)
    section.delete()


# ---------------------------------------------------------------------------
# Menu Item CRUD & Stop-list
# ---------------------------------------------------------------------------


@transaction.atomic
def create_menu_item(
    section: MenuSection,
    *,
    actor: User,
    name: str,
    price: Any,
    description: str = "",
    photo: Any = None,
    is_available: bool = True,
    sort_order: int = 0,
) -> MenuItem:
    _assert_can_manage_venue(section.venue, actor)
    cleaned_name = _clean_required_text(name, field_label="Назва позиції", max_length=150)
    cleaned_price = _validate_non_negative_price(price, field_label="Ціна")
    cleaned_order = _validate_sort_order(sort_order)
    if photo:
        _validate_image(photo)

    return MenuItem.objects.create(
        section=section,
        name=cleaned_name,
        description=(description or "").strip(),
        price=cleaned_price,
        photo=photo or "",
        is_available=bool(is_available),
        sort_order=cleaned_order,
    )


@transaction.atomic
def update_menu_item(
    item: MenuItem,
    *,
    actor: User,
    section: MenuSection,
    name: str,
    price: Any,
    description: str = "",
    photo: Any = _UNSET,
    remove_photo: bool = False,
    is_available: bool = True,
    sort_order: int = 0,
) -> MenuItem:
    _assert_can_manage_venue(item.section.venue, actor)
    if section.venue_id != item.section.venue_id:
        raise ValidationFailed("Неможливо перемістити позицію в розділ іншого закладу.")

    cleaned_name = _clean_required_text(name, field_label="Назва позиції", max_length=150)
    cleaned_price = _validate_non_negative_price(price, field_label="Ціна")
    cleaned_order = _validate_sort_order(sort_order)

    locked = MenuItem.objects.select_for_update().get(pk=item.pk)
    locked.section = section
    locked.name = cleaned_name
    locked.description = (description or "").strip()
    locked.price = cleaned_price
    locked.is_available = bool(is_available)
    locked.sort_order = cleaned_order
    update_fields = [
        "section",
        "name",
        "description",
        "price",
        "is_available",
        "sort_order",
        "updated_at",
    ]

    if photo is not _UNSET and photo is not None:
        _validate_image(photo)
        locked.photo = photo
        update_fields.append("photo")
    elif remove_photo:
        if locked.photo:
            locked.photo.delete(save=False)
        locked.photo = ""
        update_fields.append("photo")

    locked.save(update_fields=update_fields)
    return locked


@transaction.atomic
def delete_menu_item(item: MenuItem, *, actor: User) -> None:
    _assert_can_manage_venue(item.section.venue, actor)
    item.delete()


@transaction.atomic
def toggle_item_availability(
    item: MenuItem,
    *,
    actor: User,
    is_available: bool | None = None,
) -> MenuItem:
    """Instant stop-list switch for a MenuItem."""
    _assert_can_manage_venue(item.section.venue, actor)
    locked = MenuItem.objects.select_for_update().get(pk=item.pk)
    locked.is_available = (not locked.is_available) if is_available is None else bool(is_available)
    locked.save(update_fields=["is_available", "updated_at"])
    return locked


# ---------------------------------------------------------------------------
# Modifier Group CRUD
# ---------------------------------------------------------------------------


@transaction.atomic
def create_modifier_group(
    menu_item: MenuItem,
    *,
    actor: User,
    name: str,
    selection_type: str = ModifierSelectionType.SINGLE,
    is_required: bool = False,
    sort_order: int = 0,
) -> ModifierGroup:
    _assert_can_manage_venue(menu_item.section.venue, actor)
    cleaned_name = _clean_required_text(
        name, field_label="Назва групи модифікаторів", max_length=100
    )
    if selection_type not in ModifierSelectionType.values:
        raise ValidationFailed("Некоректний тип вибору модифікаторів.")
    cleaned_order = _validate_sort_order(sort_order)

    try:
        return ModifierGroup.objects.create(
            menu_item=menu_item,
            name=cleaned_name,
            selection_type=selection_type,
            is_required=bool(is_required),
            sort_order=cleaned_order,
        )
    except IntegrityError as exc:
        raise ValidationFailed(
            "Група модифікаторів із такою назвою вже існує для цієї позиції."
        ) from exc


@transaction.atomic
def update_modifier_group(
    group: ModifierGroup,
    *,
    actor: User,
    name: str,
    selection_type: str,
    is_required: bool,
    sort_order: int = 0,
) -> ModifierGroup:
    _assert_can_manage_venue(group.menu_item.section.venue, actor)
    cleaned_name = _clean_required_text(
        name, field_label="Назва групи модифікаторів", max_length=100
    )
    if selection_type not in ModifierSelectionType.values:
        raise ValidationFailed("Некоректний тип вибору модифікаторів.")
    cleaned_order = _validate_sort_order(sort_order)

    locked = ModifierGroup.objects.select_for_update().get(pk=group.pk)
    locked.name = cleaned_name
    locked.selection_type = selection_type
    locked.is_required = bool(is_required)
    locked.sort_order = cleaned_order
    try:
        locked.save(update_fields=["name", "selection_type", "is_required", "sort_order"])
    except IntegrityError as exc:
        raise ValidationFailed(
            "Група модифікаторів із такою назвою вже існує для цієї позиції."
        ) from exc
    return locked


def _resync_cart_items_after_modifier_deletion(affected_cart_item_ids: list[int]) -> None:
    """Recompute CartItem.configuration_key after cascade-deleting Modifier rows (A1).

    Prevents stale configuration_key values or unique-constraint collisions by merging
    cart lines whose remaining modifier sets became identical after modifier deletion.
    """
    if not affected_cart_item_ids:
        return
    from orders.constants import MAX_ITEM_QUANTITY
    from orders.models import CartItem

    items = list(
        CartItem.objects.select_for_update()
        .filter(pk__in=affected_cart_item_ids)
        .prefetch_related("selected_modifiers")
        .order_by("id")
    )
    for item in items:
        if not CartItem.objects.filter(pk=item.pk).exists():
            continue
        remaining_ids = sorted(
            link.modifier_id for link in item.selected_modifiers.all()
        )
        new_key = "-".join(str(mid) for mid in remaining_ids)
        if item.configuration_key == new_key:
            continue
        duplicate = (
            CartItem.objects.select_for_update()
            .filter(
                cart_id=item.cart_id,
                menu_item_id=item.menu_item_id,
                configuration_key=new_key,
            )
            .exclude(pk=item.pk)
            .first()
        )
        if duplicate is not None:
            duplicate.quantity = min(MAX_ITEM_QUANTITY, duplicate.quantity + item.quantity)
            duplicate.save(update_fields=["quantity", "updated_at"])
            item.delete()
        else:
            item.configuration_key = new_key
            item.save(update_fields=["configuration_key", "updated_at"])


@transaction.atomic
def delete_modifier_group(group: ModifierGroup, *, actor: User) -> None:
    _assert_can_manage_venue(group.menu_item.section.venue, actor)
    from orders.models import CartItemModifier

    affected_ids = list(
        CartItemModifier.objects.filter(modifier__group=group)
        .values_list("cart_item_id", flat=True)
        .distinct()
    )
    group.delete()
    _resync_cart_items_after_modifier_deletion(affected_ids)


# ---------------------------------------------------------------------------
# Modifier CRUD & Stop-list
# ---------------------------------------------------------------------------


@transaction.atomic
def create_modifier(
    group: ModifierGroup,
    *,
    actor: User,
    name: str,
    price_delta: Any = MONEY_ZERO,
    is_available: bool = True,
    sort_order: int = 0,
) -> Modifier:
    _assert_can_manage_venue(group.menu_item.section.venue, actor)
    cleaned_name = _clean_required_text(
        name, field_label="Назва модифікатора", max_length=100
    )
    cleaned_delta = _validate_non_negative_price(price_delta, field_label="Надбавка до ціни")
    cleaned_order = _validate_sort_order(sort_order)

    try:
        return Modifier.objects.create(
            group=group,
            name=cleaned_name,
            price_delta=cleaned_delta,
            is_available=bool(is_available),
            sort_order=cleaned_order,
        )
    except IntegrityError as exc:
        raise ValidationFailed(
            "Модифікатор із такою назвою вже існує в цій групі."
        ) from exc


@transaction.atomic
def update_modifier(
    modifier: Modifier,
    *,
    actor: User,
    name: str,
    price_delta: Any = MONEY_ZERO,
    is_available: bool = True,
    sort_order: int = 0,
) -> Modifier:
    _assert_can_manage_venue(modifier.group.menu_item.section.venue, actor)
    cleaned_name = _clean_required_text(
        name, field_label="Назва модифікатора", max_length=100
    )
    cleaned_delta = _validate_non_negative_price(price_delta, field_label="Надбавка до ціни")
    cleaned_order = _validate_sort_order(sort_order)

    locked = Modifier.objects.select_for_update().get(pk=modifier.pk)
    locked.name = cleaned_name
    locked.price_delta = cleaned_delta
    locked.is_available = bool(is_available)
    locked.sort_order = cleaned_order
    try:
        locked.save(update_fields=["name", "price_delta", "is_available", "sort_order"])
    except IntegrityError as exc:
        raise ValidationFailed(
            "Модифікатор із такою назвою вже існує в цій групі."
        ) from exc
    return locked


@transaction.atomic
def delete_modifier(modifier: Modifier, *, actor: User) -> None:
    _assert_can_manage_venue(modifier.group.menu_item.section.venue, actor)
    from orders.models import CartItemModifier

    affected_ids = list(
        CartItemModifier.objects.filter(modifier=modifier)
        .values_list("cart_item_id", flat=True)
        .distinct()
    )
    modifier.delete()
    _resync_cart_items_after_modifier_deletion(affected_ids)


@transaction.atomic
def toggle_modifier_availability(
    modifier: Modifier,
    *,
    actor: User,
    is_available: bool | None = None,
) -> Modifier:
    """Instant stop-list switch for a Modifier."""
    _assert_can_manage_venue(modifier.group.menu_item.section.venue, actor)
    locked = Modifier.objects.select_for_update().get(pk=modifier.pk)
    locked.is_available = (
        (not locked.is_available) if is_available is None else bool(is_available)
    )
    locked.save(update_fields=["is_available"])
    return locked
