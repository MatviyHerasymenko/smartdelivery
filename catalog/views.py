"""Views for the public venue catalog, venue menu page, and partner workspace."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from accounts.models import ClientProfile, UserRole
from accounts.services import update_client_delivery_address
from catalog.forms import (
    CatalogAddressForm,
    MenuItemForm,
    MenuSectionForm,
    ModifierForm,
    ModifierGroupForm,
    VenueProfileForm,
    build_schedule_forms,
)
from catalog.models import MenuItem, MenuSection, Modifier, ModifierGroup, Venue, Weekday
from catalog.schedule import format_working_hours_row, get_today_schedule_display, is_open_at
from catalog.selectors import (
    active_categories,
    get_venue_menu_tree,
    list_catalog_venues,
    visible_venues,
)
from catalog.services import (
    create_menu_item,
    create_menu_section,
    create_modifier,
    create_modifier_group,
    create_venue_for_partner,
    delete_menu_item,
    delete_menu_section,
    delete_modifier,
    delete_modifier_group,
    set_accepting_orders,
    toggle_item_availability,
    toggle_modifier_availability,
    update_menu_item,
    update_menu_section,
    update_modifier,
    update_modifier_group,
    update_venue_profile,
    update_working_hours,
)
from core.exceptions import DomainError, ValidationFailed
from core.geo import haversine_km, validate_coordinates
from core.http import is_ajax_request, json_domain_error, json_error, json_ok
from core.models import PlatformSettings
from core.permissions import role_required, verified_required
from orders.review_selectors import get_venue_rating_summary, get_venue_reviews

SESSION_LAT_KEY = "catalog_delivery_lat"
SESSION_LNG_KEY = "catalog_delivery_lng"
SESSION_ADDR_KEY = "catalog_delivery_address_text"


def _resolve_client_address(
    request: HttpRequest,
) -> tuple[Decimal | None, Decimal | None, str]:
    """Read active delivery coordinates/text from ClientProfile or session."""
    if request.user.is_authenticated and request.user.role == UserRole.CLIENT:
        profile = ClientProfile.objects.filter(user=request.user).first()
        if profile and profile.delivery_lat is not None and profile.delivery_lng is not None:
            return (
                profile.delivery_lat,
                profile.delivery_lng,
                profile.delivery_address_text,
            )

    raw_lat = request.session.get(SESSION_LAT_KEY)
    raw_lng = request.session.get(SESSION_LNG_KEY)
    raw_addr = request.session.get(SESSION_ADDR_KEY, "")
    if raw_lat is not None and raw_lng is not None:
        try:
            lat, lng = validate_coordinates(Decimal(str(raw_lat)), Decimal(str(raw_lng)))
            return lat, lng, str(raw_addr)
        except (InvalidOperation, ValidationFailed):
            pass
    return None, None, str(raw_addr)


def _get_partner_venue(user) -> Venue | None:
    return (
        Venue.objects.filter(owner=user)
        .select_related("category")
        .prefetch_related("working_hours")
        .first()
    )


def _assert_partner_owns_venue(request: HttpRequest, target_venue_id: int) -> Venue:
    """Return partner's own Venue or raise 403 if target belongs to another venue."""
    own_venue = _get_partner_venue(request.user)
    if own_venue is None or own_venue.pk != target_venue_id:
        raise PermissionDenied("Недостатньо прав для редагування чужого закладу.")
    return own_venue


# ---------------------------------------------------------------------------
# Public Catalog & Venue Detail
# ---------------------------------------------------------------------------


def catalog_home_view(request: HttpRequest) -> HttpResponse:
    """Catalog home page with Leaflet delivery address picker, filters, ratings, and sorting."""
    selected_category = (request.GET.get("category") or "").strip()
    search_query = (request.GET.get("q") or "").strip()
    raw_sort = (request.GET.get("sort") or "default").strip().lower()
    sort_by = raw_sort if raw_sort in {"default", "rating"} else "default"
    client_lat, client_lng, client_address_text = _resolve_client_address(request)

    venues = list_catalog_venues(
        category_slug=selected_category or None,
        query=search_query or None,
        client_lat=client_lat,
        client_lng=client_lng,
        sort_by=sort_by,
    )
    categories = list(active_categories())
    platform_settings = PlatformSettings.load()

    address_form = CatalogAddressForm(
        initial={
            "delivery_address_text": client_address_text,
            "delivery_lat": client_lat,
            "delivery_lng": client_lng,
        }
    )

    venue_markers_data = [
        {
            "id": item.venue.pk,
            "name": item.venue.name,
            "category": item.venue.category.name,
            "lat": str(item.venue.latitude),
            "lng": str(item.venue.longitude),
            "is_open": item.is_open,
            "is_paused": item.is_paused,
            "avg_rating": f"{item.avg_rating:.1f}" if item.avg_rating is not None else None,
            "reviews_count": item.reviews_count,
            "url": reverse("catalog:venue_detail", kwargs={"venue_id": item.venue.pk}),
        }
        for item in venues
    ]

    return render(
        request,
        "catalog/home.html",
        {
            "venues": venues,
            "venue_markers_data": venue_markers_data,
            "categories": categories,
            "selected_category": selected_category,
            "search_query": search_query,
            "sort_by": sort_by,
            "address_form": address_form,
            "client_lat": client_lat,
            "client_lng": client_lng,
            "client_address_text": client_address_text,
            "max_delivery_distance_km": platform_settings.max_delivery_distance_km,
        },
    )


@require_POST
def save_delivery_address_view(request: HttpRequest) -> HttpResponse:
    """Persist chosen Leaflet delivery coordinates for distance sorting in catalog."""
    form = CatalogAddressForm(request.POST)
    if not form.is_valid():
        error_msg = "Оберіть точку адреси доставки на карті."
        if form.non_field_errors():
            error_msg = form.non_field_errors()[0]
        if is_ajax_request(request):
            return json_error("validation_failed", error_msg, status=400)
        messages.error(request, error_msg)
        return redirect("catalog:home")

    lat = form.cleaned_data["delivery_lat"]
    lng = form.cleaned_data["delivery_lng"]
    address_text = (form.cleaned_data.get("delivery_address_text") or "").strip()

    if request.user.is_authenticated and request.user.role == UserRole.CLIENT:
        try:
            profile = update_client_delivery_address(
                request.user,
                delivery_lat=lat,
                delivery_lng=lng,
                delivery_address_text=address_text,
            )
            lat = profile.delivery_lat
            lng = profile.delivery_lng
        except DomainError as exc:
            if is_ajax_request(request):
                return json_domain_error(exc)
            messages.error(request, exc.message)
            return redirect("catalog:home")

    request.session[SESSION_LAT_KEY] = str(lat)
    request.session[SESSION_LNG_KEY] = str(lng)
    request.session[SESSION_ADDR_KEY] = address_text

    if is_ajax_request(request):
        return json_ok(
            {
                "delivery_lat": str(lat),
                "delivery_lng": str(lng),
                "delivery_address_text": address_text,
            },
            message="Адресу доставки збережено.",
        )

    messages.success(request, "Адресу доставки збережено. Заклади відсортовано за відстанню.")
    return redirect("catalog:home")


def venue_detail_view(request: HttpRequest, venue_id: int) -> HttpResponse:
    """Display a visible venue's menu by sections, modifiers, and stop-list badges."""
    venue = visible_venues().filter(pk=venue_id).first()
    if venue is None:
        raise Http404("Заклад не знайдено.")

    hours_map = {row.weekday: row for row in venue.working_hours.all()}
    venue_is_open = is_open_at(venue, hours_by_weekday=hours_map)
    today_schedule = get_today_schedule_display(venue, hours_by_weekday=hours_map)
    weekly_schedule = [
        {
            "day_label": Weekday(day).label,
            "schedule_text": format_working_hours_row(hours_map.get(day)),
        }
        for day in Weekday.values
    ]

    client_lat, client_lng, client_address_text = _resolve_client_address(request)
    platform_settings = PlatformSettings.load()
    distance_km = None
    within_range = None
    estimated_delivery_fee = None
    if client_lat is not None and client_lng is not None:
        distance_km = haversine_km(client_lat, client_lng, venue.latitude, venue.longitude)
        within_range = distance_km <= platform_settings.max_delivery_distance_km
        if within_range:
            from orders.pricing import calculate_delivery_fee

            estimated_delivery_fee = calculate_delivery_fee(
                distance_km,
                delivery_base_fee=platform_settings.delivery_base_fee,
                delivery_fee_per_km=platform_settings.delivery_fee_per_km,
            )

    menu_sections = get_venue_menu_tree(venue)
    rating_summary = get_venue_rating_summary(venue, include_distribution=True)
    venue_reviews = get_venue_reviews(venue, limit=20)

    menu_items_data = {}
    for section in menu_sections:
        for item in section.items.all():
            menu_items_data[str(item.pk)] = {
                "id": item.pk,
                "name": item.name,
                "description": item.description,
                "price": str(item.price),
                "is_available": item.is_available,
                "modifier_groups": [
                    {
                        "id": group.pk,
                        "name": group.name,
                        "selection_type": group.selection_type,
                        "selection_type_label": group.get_selection_type_display(),
                        "is_required": group.is_required,
                        "modifiers": [
                            {
                                "id": mod.pk,
                                "name": mod.name,
                                "price_delta": str(mod.price_delta),
                                "is_available": mod.is_available,
                            }
                            for mod in group.modifiers.all()
                        ],
                    }
                    for group in item.modifier_groups.all()
                ],
            }

    return render(
        request,
        "catalog/venue_detail.html",
        {
            "venue": venue,
            "is_open": venue_is_open,
            "is_paused": not venue.is_accepting_orders,
            "today_schedule": today_schedule,
            "weekly_schedule": weekly_schedule,
            "effective_min_order_amount": venue.get_effective_min_order_amount(platform_settings),
            "distance_km": distance_km,
            "within_range": within_range,
            "estimated_delivery_fee": estimated_delivery_fee,
            "max_delivery_distance_km": platform_settings.max_delivery_distance_km,
            "client_address_text": client_address_text,
            "menu_sections": menu_sections,
            "menu_items_data": menu_items_data,
            "rating_summary": rating_summary,
            "venue_reviews": venue_reviews,
        },
    )


# ---------------------------------------------------------------------------
# Partner Workspace — Venue Profile & Working Hours
# ---------------------------------------------------------------------------


@role_required(UserRole.PARTNER)
@verified_required
def partner_profile_view(request: HttpRequest) -> HttpResponse:
    """View and edit partner's venue profile (or create one if not yet registered)."""
    venue = _get_partner_venue(request.user)
    current_cat_id = venue.category_id if venue else None

    if request.method == "POST":
        form = VenueProfileForm(
            request.POST,
            request.FILES,
            current_category_id=current_cat_id,
        )
        if form.is_valid():
            cd = form.cleaned_data
            try:
                if venue is None:
                    create_venue_for_partner(
                        request.user,
                        {
                            "name": cd["name"],
                            "category": cd["category"],
                            "description": cd.get("description", ""),
                            "phone": cd["phone"],
                            "logo": cd.get("logo"),
                            "address_text": cd["address_text"],
                            "latitude": cd["latitude"],
                            "longitude": cd["longitude"],
                            "min_order_amount": cd.get("min_order_amount"),
                            "default_prep_minutes": cd.get("default_prep_minutes") or 25,
                            "payout_details": cd.get("payout_details", ""),
                        },
                    )
                    messages.success(request, "Профіль закладу створено.")
                else:
                    update_venue_profile(
                        venue,
                        actor=request.user,
                        name=cd["name"],
                        category=cd["category"],
                        description=cd.get("description", ""),
                        phone=cd["phone"],
                        address_text=cd["address_text"],
                        latitude=cd["latitude"],
                        longitude=cd["longitude"],
                        logo=cd.get("logo"),
                        remove_logo=cd.get("remove_logo", False),
                        min_order_amount=cd.get("min_order_amount"),
                        default_prep_minutes=(
                            cd.get("default_prep_minutes")
                            if cd.get("default_prep_minutes") is not None
                            else venue.default_prep_minutes
                        ),
                        payout_details=cd.get("payout_details", ""),
                    )
                    messages.success(request, "Профіль закладу оновлено.")
            except DomainError as exc:
                form.add_error(None, exc.message)
            else:
                return redirect("catalog:partner_profile")
    else:
        initial = {}
        if venue is not None:
            initial = {
                "name": venue.name,
                "category": venue.category_id,
                "description": venue.description,
                "phone": venue.phone,
                "address_text": venue.address_text,
                "latitude": venue.latitude,
                "longitude": venue.longitude,
                "min_order_amount": venue.min_order_amount,
                "default_prep_minutes": venue.default_prep_minutes,
                "payout_details": venue.payout_details,
            }
        form = VenueProfileForm(initial=initial, current_category_id=current_cat_id)

    return render(
        request,
        "catalog/partner_profile.html",
        {"venue": venue, "form": form},
    )


@role_required(UserRole.PARTNER)
@verified_required
def partner_schedule_view(request: HttpRequest) -> HttpResponse:
    """Manage 7-day working hours and manual pause for the partner's venue."""
    venue = _get_partner_venue(request.user)
    if venue is None:
        messages.info(request, "Спочатку заповніть профіль закладу.")
        return redirect("catalog:partner_profile")

    existing_hours = list(venue.working_hours.order_by("weekday"))

    if request.method == "POST":
        day_forms = build_schedule_forms(existing_hours, data=request.POST)
        if all(f.is_valid() for f in day_forms):
            entries = [
                {
                    "weekday": f.cleaned_data["weekday"],
                    "mode": f.cleaned_data["mode"],
                    "opens_at": f.cleaned_data["opens_at"],
                    "closes_at": f.cleaned_data["closes_at"],
                }
                for f in day_forms
            ]
            try:
                update_working_hours(venue, actor=request.user, schedule_entries=entries)
            except DomainError as exc:
                messages.error(request, exc.message)
            else:
                messages.success(request, "Графік роботи збережено.")
                return redirect("catalog:partner_schedule")
    else:
        day_forms = build_schedule_forms(existing_hours)

    hours_map = {row.weekday: row for row in existing_hours}
    return render(
        request,
        "catalog/partner_schedule.html",
        {
            "venue": venue,
            "day_forms": day_forms,
            "is_open_now": is_open_at(venue, hours_by_weekday=hours_map),
            "today_schedule": get_today_schedule_display(venue, hours_by_weekday=hours_map),
        },
    )


@role_required(UserRole.PARTNER)
@verified_required
@require_POST
def partner_toggle_accepting_view(request: HttpRequest) -> HttpResponse:
    """Toggle manual pause (`is_accepting_orders`) for the partner's venue."""
    venue = _get_partner_venue(request.user)
    if venue is None:
        if is_ajax_request(request):
            return json_error("not_found", "Заклад не знайдено.", status=404)
        return redirect("catalog:partner_profile")

    raw_state = request.POST.get("is_accepting_orders")
    if raw_state in {"true", "1", "on"}:
        target_state = True
    elif raw_state in {"false", "0", "off"}:
        target_state = False
    else:
        target_state = not venue.is_accepting_orders

    try:
        updated = set_accepting_orders(
            venue,
            actor=request.user,
            is_accepting_orders=target_state,
        )
    except DomainError as exc:
        if is_ajax_request(request):
            return json_domain_error(exc)
        messages.error(request, exc.message)
        return redirect("catalog:partner_schedule")

    status_text = (
        "Прийом замовлень відновлено."
        if updated.is_accepting_orders
        else "Прийом замовлень тимчасово призупинено."
    )
    if is_ajax_request(request):
        return json_ok(
            {"is_accepting_orders": updated.is_accepting_orders},
            message=status_text,
        )
    messages.success(request, status_text)
    next_url = (request.POST.get("next") or "").strip()
    if next_url and url_has_allowed_host_and_scheme(
        url=next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(next_url)
    return redirect("catalog:partner_schedule")


# ---------------------------------------------------------------------------
# Partner Workspace — Menu, Modifiers & Stop-List
# ---------------------------------------------------------------------------


@role_required(UserRole.PARTNER)
@verified_required
def partner_menu_view(request: HttpRequest) -> HttpResponse:
    """Partner menu management dashboard (sections, items, modifiers, stop-list)."""
    venue = _get_partner_venue(request.user)
    if venue is None:
        messages.info(request, "Спочатку заповніть профіль закладу.")
        return redirect("catalog:partner_profile")

    menu_sections = get_venue_menu_tree(venue)
    sections_qs = MenuSection.objects.filter(venue=venue).order_by("sort_order", "id")

    return render(
        request,
        "catalog/partner_menu.html",
        {
            "venue": venue,
            "menu_sections": menu_sections,
            "section_form": MenuSectionForm(),
            "item_form": MenuItemForm(sections_qs=sections_qs),
            "modgroup_form": ModifierGroupForm(),
            "modifier_form": ModifierForm(),
        },
    )


@role_required(UserRole.PARTNER)
@verified_required
@require_POST
def partner_section_create_view(request: HttpRequest) -> HttpResponse:
    venue = _get_partner_venue(request.user)
    if venue is None:
        return redirect("catalog:partner_profile")

    form = MenuSectionForm(request.POST)
    if form.is_valid():
        try:
            create_menu_section(
                venue,
                actor=request.user,
                name=form.cleaned_data["name"],
                sort_order=form.cleaned_data["sort_order"],
            )
        except DomainError as exc:
            messages.error(request, exc.message)
        else:
            messages.success(request, "Розділ меню створено.")
    else:
        messages.error(request, "Перевірте коректність даних розділу меню.")
    return redirect("catalog:partner_menu")


@role_required(UserRole.PARTNER)
@verified_required
@require_POST
def partner_section_edit_view(request: HttpRequest, section_id: int) -> HttpResponse:
    section = get_object_or_404(MenuSection.objects.select_related("venue"), pk=section_id)
    _assert_partner_owns_venue(request, section.venue_id)

    form = MenuSectionForm(request.POST)
    if form.is_valid():
        try:
            update_menu_section(
                section,
                actor=request.user,
                name=form.cleaned_data["name"],
                sort_order=form.cleaned_data["sort_order"],
            )
        except DomainError as exc:
            messages.error(request, exc.message)
        else:
            messages.success(request, "Розділ меню оновлено.")
    else:
        messages.error(request, "Перевірте коректність даних розділу меню.")
    return redirect("catalog:partner_menu")


@role_required(UserRole.PARTNER)
@verified_required
@require_POST
def partner_section_delete_view(request: HttpRequest, section_id: int) -> HttpResponse:
    section = get_object_or_404(MenuSection.objects.select_related("venue"), pk=section_id)
    _assert_partner_owns_venue(request, section.venue_id)

    delete_menu_section(section, actor=request.user)
    messages.success(request, "Розділ меню видалено.")
    return redirect("catalog:partner_menu")


@role_required(UserRole.PARTNER)
@verified_required
@require_POST
def partner_item_create_view(request: HttpRequest) -> HttpResponse:
    venue = _get_partner_venue(request.user)
    if venue is None:
        return redirect("catalog:partner_profile")

    sections_qs = MenuSection.objects.filter(venue=venue).order_by("sort_order", "id")
    form = MenuItemForm(request.POST, request.FILES, sections_qs=sections_qs)
    if form.is_valid():
        cd = form.cleaned_data
        try:
            create_menu_item(
                cd["section"],
                actor=request.user,
                name=cd["name"],
                price=cd["price"],
                description=cd.get("description", ""),
                photo=cd.get("photo"),
                is_available=cd.get("is_available", True),
                sort_order=cd["sort_order"],
            )
        except DomainError as exc:
            messages.error(request, exc.message)
        else:
            messages.success(request, "Позицію меню додано.")
    else:
        first_err = next(iter(form.errors.values()))[0] if form.errors else "Некоректні дані позиції."
        messages.error(request, first_err)
    return redirect("catalog:partner_menu")


@role_required(UserRole.PARTNER)
@verified_required
@require_POST
def partner_item_edit_view(request: HttpRequest, item_id: int) -> HttpResponse:
    item = get_object_or_404(
        MenuItem.objects.select_related("section", "section__venue"),
        pk=item_id,
    )
    venue = _assert_partner_owns_venue(request, item.section.venue_id)

    sections_qs = MenuSection.objects.filter(venue=venue).order_by("sort_order", "id")
    form = MenuItemForm(request.POST, request.FILES, sections_qs=sections_qs)
    if form.is_valid():
        cd = form.cleaned_data
        try:
            update_menu_item(
                item,
                actor=request.user,
                section=cd["section"],
                name=cd["name"],
                price=cd["price"],
                description=cd.get("description", ""),
                photo=cd.get("photo"),
                remove_photo=cd.get("remove_photo", False),
                is_available=cd.get("is_available", True),
                sort_order=cd["sort_order"],
            )
        except DomainError as exc:
            messages.error(request, exc.message)
        else:
            messages.success(request, "Позицію меню оновлено.")
    else:
        first_err = next(iter(form.errors.values()))[0] if form.errors else "Некоректні дані позиції."
        messages.error(request, first_err)
    return redirect("catalog:partner_menu")


@role_required(UserRole.PARTNER)
@verified_required
@require_POST
def partner_item_delete_view(request: HttpRequest, item_id: int) -> HttpResponse:
    item = get_object_or_404(
        MenuItem.objects.select_related("section", "section__venue"),
        pk=item_id,
    )
    _assert_partner_owns_venue(request, item.section.venue_id)

    delete_menu_item(item, actor=request.user)
    messages.success(request, "Позицію меню видалено.")
    return redirect("catalog:partner_menu")


@role_required(UserRole.PARTNER)
@verified_required
@require_POST
def partner_item_toggle_availability_view(
    request: HttpRequest,
    item_id: int,
) -> HttpResponse:
    """Instant stop-list toggle for a menu item (supports both HTML POST and AJAX JSON)."""
    item = get_object_or_404(
        MenuItem.objects.select_related("section", "section__venue"),
        pk=item_id,
    )
    try:
        _assert_partner_owns_venue(request, item.section.venue_id)
    except PermissionDenied:
        if is_ajax_request(request):
            return json_error("forbidden", "Недостатньо прав для редагування чужого закладу.", status=403)
        raise

    updated = toggle_item_availability(item, actor=request.user)
    msg = (
        f"Позицію «{updated.name}» повернено в наявність."
        if updated.is_available
        else f"Позицію «{updated.name}» додано до стоп-листа."
    )
    if is_ajax_request(request):
        return json_ok(
            {"id": updated.pk, "is_available": updated.is_available},
            message=msg,
        )
    messages.success(request, msg)
    return redirect("catalog:partner_menu")


@role_required(UserRole.PARTNER)
@verified_required
@require_POST
def partner_modgroup_create_view(request: HttpRequest, item_id: int) -> HttpResponse:
    item = get_object_or_404(
        MenuItem.objects.select_related("section", "section__venue"),
        pk=item_id,
    )
    _assert_partner_owns_venue(request, item.section.venue_id)

    form = ModifierGroupForm(request.POST)
    if form.is_valid():
        cd = form.cleaned_data
        try:
            create_modifier_group(
                item,
                actor=request.user,
                name=cd["name"],
                selection_type=cd["selection_type"],
                is_required=cd.get("is_required", False),
                sort_order=cd["sort_order"],
            )
        except DomainError as exc:
            messages.error(request, exc.message)
        else:
            messages.success(request, "Групу модифікаторів створено.")
    else:
        messages.error(request, "Перевірте дані групи модифікаторів.")
    return redirect("catalog:partner_menu")


@role_required(UserRole.PARTNER)
@verified_required
@require_POST
def partner_modgroup_edit_view(request: HttpRequest, group_id: int) -> HttpResponse:
    group = get_object_or_404(
        ModifierGroup.objects.select_related("menu_item__section__venue"),
        pk=group_id,
    )
    _assert_partner_owns_venue(request, group.menu_item.section.venue_id)

    form = ModifierGroupForm(request.POST)
    if form.is_valid():
        cd = form.cleaned_data
        try:
            update_modifier_group(
                group,
                actor=request.user,
                name=cd["name"],
                selection_type=cd["selection_type"],
                is_required=cd.get("is_required", False),
                sort_order=cd["sort_order"],
            )
        except DomainError as exc:
            messages.error(request, exc.message)
        else:
            messages.success(request, "Групу модифікаторів оновлено.")
    else:
        messages.error(request, "Перевірте дані групи модифікаторів.")
    return redirect("catalog:partner_menu")


@role_required(UserRole.PARTNER)
@verified_required
@require_POST
def partner_modgroup_delete_view(request: HttpRequest, group_id: int) -> HttpResponse:
    group = get_object_or_404(
        ModifierGroup.objects.select_related("menu_item__section__venue"),
        pk=group_id,
    )
    _assert_partner_owns_venue(request, group.menu_item.section.venue_id)

    delete_modifier_group(group, actor=request.user)
    messages.success(request, "Групу модифікаторів видалено.")
    return redirect("catalog:partner_menu")


@role_required(UserRole.PARTNER)
@verified_required
@require_POST
def partner_modifier_create_view(request: HttpRequest, group_id: int) -> HttpResponse:
    group = get_object_or_404(
        ModifierGroup.objects.select_related("menu_item__section__venue"),
        pk=group_id,
    )
    _assert_partner_owns_venue(request, group.menu_item.section.venue_id)

    form = ModifierForm(request.POST)
    if form.is_valid():
        cd = form.cleaned_data
        try:
            create_modifier(
                group,
                actor=request.user,
                name=cd["name"],
                price_delta=cd["price_delta"],
                is_available=cd.get("is_available", True),
                sort_order=cd["sort_order"],
            )
        except DomainError as exc:
            messages.error(request, exc.message)
        else:
            messages.success(request, "Модифікатор додано.")
    else:
        messages.error(request, "Перевірте дані модифікатора.")
    return redirect("catalog:partner_menu")


@role_required(UserRole.PARTNER)
@verified_required
@require_POST
def partner_modifier_edit_view(request: HttpRequest, modifier_id: int) -> HttpResponse:
    modifier = get_object_or_404(
        Modifier.objects.select_related("group__menu_item__section__venue"),
        pk=modifier_id,
    )
    _assert_partner_owns_venue(request, modifier.group.menu_item.section.venue_id)

    form = ModifierForm(request.POST)
    if form.is_valid():
        cd = form.cleaned_data
        try:
            update_modifier(
                modifier,
                actor=request.user,
                name=cd["name"],
                price_delta=cd["price_delta"],
                is_available=cd.get("is_available", True),
                sort_order=cd["sort_order"],
            )
        except DomainError as exc:
            messages.error(request, exc.message)
        else:
            messages.success(request, "Модифікатор оновлено.")
    else:
        messages.error(request, "Перевірте дані модифікатора.")
    return redirect("catalog:partner_menu")


@role_required(UserRole.PARTNER)
@verified_required
@require_POST
def partner_modifier_delete_view(request: HttpRequest, modifier_id: int) -> HttpResponse:
    modifier = get_object_or_404(
        Modifier.objects.select_related("group__menu_item__section__venue"),
        pk=modifier_id,
    )
    _assert_partner_owns_venue(request, modifier.group.menu_item.section.venue_id)

    delete_modifier(modifier, actor=request.user)
    messages.success(request, "Модифікатор видалено.")
    return redirect("catalog:partner_menu")


@role_required(UserRole.PARTNER)
@verified_required
@require_POST
def partner_modifier_toggle_availability_view(
    request: HttpRequest,
    modifier_id: int,
) -> HttpResponse:
    """Instant stop-list toggle for a modifier (supports HTML POST and AJAX JSON)."""
    modifier = get_object_or_404(
        Modifier.objects.select_related("group__menu_item__section__venue"),
        pk=modifier_id,
    )
    try:
        _assert_partner_owns_venue(request, modifier.group.menu_item.section.venue_id)
    except PermissionDenied:
        if is_ajax_request(request):
            return json_error("forbidden", "Недостатньо прав для редагування чужого закладу.", status=403)
        raise

    updated = toggle_modifier_availability(modifier, actor=request.user)
    msg = (
        f"Модифікатор «{updated.name}» повернено в наявність."
        if updated.is_available
        else f"Модифікатор «{updated.name}» додано до стоп-листа."
    )
    if is_ajax_request(request):
        return json_ok(
            {"id": updated.pk, "is_available": updated.is_available},
            message=msg,
        )
    messages.success(request, msg)
    return redirect("catalog:partner_menu")
