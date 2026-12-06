"""Read-only selectors for the public catalog and venue menu tree."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from django.db.models import Count, Prefetch, Q, QuerySet
from django.utils import timezone

from catalog.models import MenuItem, MenuSection, Modifier, ModifierGroup, Venue, VenueCategory
from catalog.schedule import get_today_schedule_display, is_open_at
from core.geo import haversine_km, validate_coordinates
from core.models import PlatformSettings
from orders.review_selectors import get_venue_rating_map


@dataclass(frozen=True)
class CatalogVenueItem:
    """View model for a single venue card in the catalog with live ratings & distance."""

    venue: Venue
    is_open: bool
    today_schedule: str
    distance_km: Decimal | None
    within_delivery_range: bool | None
    is_paused: bool = False
    available_items_count: int = 0
    has_available_items: bool = True
    effective_min_order_amount: Decimal = Decimal("0.00")
    avg_rating: Decimal | None = None
    reviews_count: int = 0


def active_categories() -> QuerySet[VenueCategory]:
    """Return active venue categories ordered for catalog filter display."""
    return VenueCategory.objects.filter(is_active=True).order_by("sort_order", "name")


def visible_venues() -> QuerySet[Venue]:
    """Return venues eligible to appear in the public catalog (02_DB_SCHEMA.md §4.2).

    Visibility condition:
    `venue.is_active AND owner.is_active AND owner.is_verified AND category.is_active`.
    """
    return (
        Venue.objects.filter(
            is_active=True,
            owner__is_active=True,
            owner__is_verified=True,
            category__is_active=True,
        )
        .select_related("category", "owner")
        .prefetch_related("working_hours")
        .annotate(
            available_items_count=Count(
                "menu_sections__items",
                filter=Q(menu_sections__items__is_available=True),
                distinct=True,
            )
        )
    )


def list_catalog_venues(
    *,
    category_slug: str | None = None,
    query: str | None = None,
    client_lat: Decimal | str | float | None = None,
    client_lng: Decimal | str | float | None = None,
    sort_by: str = "default",
    now: datetime | None = None,
) -> list[CatalogVenueItem]:
    """Filter visible venues, evaluate open status, compute Haversine distance & ratings, and sort.

    Smart sorting (Б4 + Г4):
    - Default: open & within-range venues first, non-empty menus before empty ones,
      then ascending Haversine distance (closest first) or alphabetical name.
    - `sort_by="rating"`: open & within-range & non-empty venues first, then highest
      average rating descending, review count descending, then distance / name.
    """
    moment = now if now is not None else timezone.now()
    qs = visible_venues()

    cleaned_slug = (category_slug or "").strip()
    if cleaned_slug:
        qs = qs.filter(category__slug=cleaned_slug)

    cleaned_query = (query or "").strip()
    if cleaned_query:
        qs = qs.filter(name__icontains=cleaned_query)

    has_coords = client_lat is not None and client_lng is not None
    validated_coords: tuple[Decimal, Decimal] | None = None
    platform_settings = PlatformSettings.load()
    max_distance_km: Decimal | None = None
    if has_coords:
        validated_coords = validate_coordinates(client_lat, client_lng)
        max_distance_km = platform_settings.max_delivery_distance_km

    venues_list = list(qs)
    rating_map = get_venue_rating_map(venue.pk for venue in venues_list)

    items: list[CatalogVenueItem] = []
    for venue in venues_list:
        hours_map = {row.weekday: row for row in venue.working_hours.all()}
        venue_is_open = is_open_at(venue, moment, hours_by_weekday=hours_map)
        today_schedule = get_today_schedule_display(
            venue,
            moment,
            hours_by_weekday=hours_map,
        )

        distance_km: Decimal | None = None
        within_range: bool | None = None
        if validated_coords is not None:
            distance_km = haversine_km(
                validated_coords[0],
                validated_coords[1],
                venue.latitude,
                venue.longitude,
            )
            assert max_distance_km is not None
            within_range = distance_km <= max_distance_km

        avail_count = int(getattr(venue, "available_items_count", 0) or 0)
        rating_info = rating_map.get(venue.pk)
        items.append(
            CatalogVenueItem(
                venue=venue,
                is_open=venue_is_open,
                is_paused=not venue.is_accepting_orders,
                today_schedule=today_schedule,
                distance_km=distance_km,
                within_delivery_range=within_range,
                available_items_count=avail_count,
                has_available_items=avail_count > 0,
                effective_min_order_amount=venue.get_effective_min_order_amount(platform_settings),
                avg_rating=rating_info.average if rating_info else None,
                reviews_count=rating_info.count if rating_info else 0,
            )
        )

    if sort_by == "rating":
        items.sort(
            key=lambda item: (
                not (
                    item.is_open
                    and (validated_coords is None or bool(item.within_delivery_range))
                ),
                not item.has_available_items,
                item.avg_rating is None,
                -(item.avg_rating if item.avg_rating is not None else Decimal("0.0")),
                -item.reviews_count,
                item.distance_km if item.distance_km is not None else Decimal("999999.99"),
                item.venue.name.lower(),
            )
        )
    elif validated_coords is not None:
        items.sort(
            key=lambda item: (
                not (item.is_open and bool(item.within_delivery_range)),
                not item.has_available_items,
                item.distance_km if item.distance_km is not None else Decimal("999999.99"),
                item.venue.name.lower(),
            )
        )
    else:
        items.sort(
            key=lambda item: (
                not item.is_open,
                not item.has_available_items,
                item.venue.name.lower(),
            )
        )

    return items


def get_partner_visibility_checklist(venue: Venue | None, owner) -> dict:
    """Compute onboarding / catalog visibility checklist («Онбординг-світлофор», Г4)."""
    if venue is None:
        return {
            "is_visible_in_catalog": False,
            "can_receive_orders": False,
            "missing_reasons": ["Створіть профіль закладу, щоб з'явитися у каталозі."],
            "available_items_count": 0,
            "is_open_now": False,
            "is_accepting_orders": False,
            "is_active": False,
        }

    avail_items = MenuItem.objects.filter(section__venue=venue, is_available=True).count()
    hours_map = {row.weekday: row for row in venue.working_hours.all()}
    open_now = is_open_at(venue, hours_by_weekday=hours_map)
    category_active = bool(venue.category and venue.category.is_active)
    visible_in_catalog = bool(
        venue.is_active and owner.is_active and owner.is_verified and category_active
    )

    missing: list[str] = []
    if not owner.is_verified:
        missing.append("Очікується верифікація партнера адміністратором.")
    if not venue.is_active:
        missing.append("Заклад наразі деактивований адміністратором (прихований із каталогу).")
    if not category_active:
        missing.append("Категорія закладу тимчасово неактивна — зверніться до підтримки.")
    if avail_items == 0:
        missing.append("У меню немає жодної доступної позиції — додайте страви або зніміть зі стоп-листа.")
    if not venue.is_accepting_orders:
        missing.append("Прийом замовлень поставлено на паузу (ручне призупинення).")
    elif not open_now:
        missing.append("Зараз поза робочим графіком закладу (клієнти бачать статус «Зачинено»).")

    return {
        "is_visible_in_catalog": visible_in_catalog,
        "can_receive_orders": visible_in_catalog and avail_items > 0 and open_now,
        "missing_reasons": missing,
        "available_items_count": avail_items,
        "is_open_now": open_now,
        "is_accepting_orders": venue.is_accepting_orders,
        "is_active": venue.is_active,
    }


def get_venue_menu_tree(venue: Venue) -> list[MenuSection]:
    """Load all menu sections with prefetched items, modifier groups, and modifiers."""
    modifiers_qs = Modifier.objects.order_by("sort_order", "id")
    groups_qs = ModifierGroup.objects.order_by("sort_order", "id").prefetch_related(
        Prefetch("modifiers", queryset=modifiers_qs)
    )
    items_qs = MenuItem.objects.order_by("sort_order", "id").prefetch_related(
        Prefetch("modifier_groups", queryset=groups_qs)
    )
    sections_qs = (
        MenuSection.objects.filter(venue=venue)
        .order_by("sort_order", "id")
        .prefetch_related(Prefetch("items", queryset=items_qs))
    )
    return list(sections_qs)
