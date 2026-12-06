"""Views for cart, checkout, client order tracking, and partner order management."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import json
from typing import Any

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Prefetch, Q, Sum
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET, require_POST

from accounts.models import ClientProfile, UserRole
from accounts.services import update_client_delivery_address
from catalog.forms import CatalogAddressForm
from catalog.models import Venue
from catalog.schedule import is_open_at
from catalog.selectors import get_partner_visibility_checklist
from core.exceptions import DomainError, ValidationFailed
from core.geo import haversine_km, validate_coordinates
from core.http import is_ajax_request, json_domain_error, json_error, json_ok
from core.models import PlatformSettings
from core.permissions import role_required, verified_required
from core.timeutils import to_kyiv
from orders.cart_services import (
    add_to_cart,
    clear_cart,
    get_or_create_cart,
    remove_cart_item,
    reorder_to_cart,
    update_cart_item_quantity,
)
from orders.guest_cart import (
    add_to_guest_cart,
    build_guest_cart_summary,
    clear_guest_cart,
    get_guest_cart_items_count,
    remove_guest_cart_item,
    update_guest_cart_item,
)
from orders.checkout_services import (
    QuoteChangedError,
    create_order_from_cart,
    prepare_checkout,
)
from orders.constants import FINAL_STATUSES, OrderStatus, PaymentMethod
from orders.forms import CheckoutForm
from orders.models import CartItem, Order, OrderItem
from orders.pricing import build_cart_summary
from orders.selectors import (
    READY_DISPLAY_STATUSES,
    TIMEOUT_ELIGIBLE_STATUSES,
    get_client_order_status_payload,
    get_partner_orders_for_dashboard,
    get_partner_orders_poll_payload,
)
from orders.services import (
    cancel_order_by_client,
    cancel_order_by_partner,
    confirm_order,
    expire_order_if_overdue,
    mark_order_ready,
    reject_order,
)

SESSION_LAT_KEY = "catalog_delivery_lat"
SESSION_LNG_KEY = "catalog_delivery_lng"
SESSION_ADDR_KEY = "catalog_delivery_address_text"


def _cart_items_total_count(user) -> int:
    return int(
        CartItem.objects.filter(cart__client=user).aggregate(total=Sum("quantity"))[
            "total"
        ]
        or 0
    )


def _parse_cart_add_payload(request: HttpRequest) -> tuple[int, list[Any], int, bool]:
    """Parse add-to-cart request body from either JSON or standard HTML POST."""
    if request.content_type and "application/json" in request.content_type:
        try:
            body = json.loads(request.body.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValidationFailed("Некоректний формат JSON-запиту.") from exc
        if not isinstance(body, dict):
            raise ValidationFailed("Некоректний формат JSON-запиту.")

        raw_item_id = body.get("menu_item_id")
        raw_mod_ids = body.get("modifier_ids", [])
        raw_qty = body.get("quantity", 1)
        raw_replace = body.get("replace_venue", False)
        if not isinstance(raw_mod_ids, list):
            raise ValidationFailed("Список модифікаторів має бути масивом.")
        replace_venue = bool(raw_replace)
    else:
        raw_item_id = request.POST.get("menu_item_id")
        raw_mod_ids = request.POST.getlist("modifier_ids")
        raw_qty = request.POST.get("quantity", "1")
        raw_replace = (request.POST.get("replace_venue") or "").strip().lower()
        replace_venue = raw_replace in {"1", "true", "yes", "on"}

    try:
        menu_item_id = int(raw_item_id)
    except (TypeError, ValueError) as exc:
        raise ValidationFailed("Не вказано коректну позицію меню.") from exc

    if isinstance(raw_qty, bool):
        raise ValidationFailed("Кількість позиції має бути цілим числом.")
    try:
        quantity = int(raw_qty)
    except (TypeError, ValueError) as exc:
        raise ValidationFailed("Кількість позиції має бути цілим числом.") from exc

    return menu_item_id, raw_mod_ids, quantity, replace_venue


def _resolve_client_address_for_checkout(request: HttpRequest):
    profile = ClientProfile.objects.filter(user=request.user).first()
    if profile and profile.delivery_lat is not None and profile.delivery_lng is not None:
        return profile.delivery_lat, profile.delivery_lng, profile.delivery_address_text
    raw_lat = request.session.get(SESSION_LAT_KEY)
    raw_lng = request.session.get(SESSION_LNG_KEY)
    raw_addr = request.session.get(SESSION_ADDR_KEY, "")
    return raw_lat, raw_lng, raw_addr


# ---------------------------------------------------------------------------
# Cart Views (Client DB Cart + Anonymous Guest Session Cart, Г1)
# ---------------------------------------------------------------------------


def _assert_client_or_guest(request: HttpRequest) -> HttpResponse | None:
    """Block authenticated non-client or inactive users (403) while allowing active clients and guests."""
    if request.user.is_authenticated and (
        not request.user.is_active or request.user.role != UserRole.CLIENT
    ):
        if is_ajax_request(request):
            return json_error(
                "forbidden",
                "Кошик доступний лише для клієнтів.",
                status=403,
            )
        raise PermissionDenied("Кошик доступний лише для клієнтів.")
    return None


def _resolve_cart_preview_coords(request: HttpRequest) -> tuple[Decimal | None, Decimal | None]:
    if request.user.is_authenticated and request.user.role == UserRole.CLIENT:
        profile = ClientProfile.objects.filter(user=request.user).first()
        if profile and profile.delivery_lat is not None and profile.delivery_lng is not None:
            return profile.delivery_lat, profile.delivery_lng
    raw_lat = request.session.get(SESSION_LAT_KEY)
    raw_lng = request.session.get(SESSION_LNG_KEY)
    if raw_lat is not None and raw_lng is not None:
        try:
            return validate_coordinates(Decimal(str(raw_lat)), Decimal(str(raw_lng)))
        except (InvalidOperation, ValidationFailed):
            pass
    return None, None


@require_GET
def cart_detail_view(request: HttpRequest) -> HttpResponse:
    """Display shopping cart with live catalog prices, distance preview, and guest support."""
    denied = _assert_client_or_guest(request)
    if denied is not None:
        return denied

    is_guest = not request.user.is_authenticated
    if is_guest:
        summary = build_guest_cart_summary(request.session)
    else:
        cart = get_or_create_cart(request.user)
        summary = build_cart_summary(cart)

    venue_is_open = is_open_at(summary.venue) if summary.venue is not None else False
    venue_is_paused = (
        not summary.venue.is_accepting_orders if summary.venue is not None else False
    )
    platform_settings = PlatformSettings.load()
    distance_km = None
    within_range = None
    estimated_delivery_fee = None
    if summary.venue is not None:
        lat, lng = _resolve_cart_preview_coords(request)
        if lat is not None and lng is not None:
            distance_km = haversine_km(lat, lng, summary.venue.latitude, summary.venue.longitude)
            within_range = distance_km <= platform_settings.max_delivery_distance_km
            if within_range:
                from orders.pricing import calculate_delivery_fee

                estimated_delivery_fee = calculate_delivery_fee(
                    distance_km,
                    delivery_base_fee=platform_settings.delivery_base_fee,
                    delivery_fee_per_km=platform_settings.delivery_fee_per_km,
                )

    return render(
        request,
        "orders/cart.html",
        {
            "summary": summary,
            "venue_is_open": venue_is_open,
            "venue_is_paused": venue_is_paused,
            "is_guest_cart": is_guest,
            "distance_km": distance_km,
            "within_range": within_range,
            "estimated_delivery_fee": estimated_delivery_fee,
            "delivery_base_fee": platform_settings.delivery_base_fee,
            "delivery_fee_per_km": platform_settings.delivery_fee_per_km,
            "max_delivery_distance_km": platform_settings.max_delivery_distance_km,
        },
    )


def _safe_cart_redirect(request: HttpRequest) -> HttpResponse:
    """Redirect to a validated local `next` / `HTTP_REFERER` URL, or fall back to cart."""
    next_url = request.POST.get("next") or request.META.get("HTTP_REFERER")
    if next_url and url_has_allowed_host_and_scheme(
        url=next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(next_url)
    return redirect("orders:cart")


@require_POST
def cart_add_view(request: HttpRequest) -> HttpResponse:
    """Add a menu item (with selected modifiers) to client DB cart or guest session cart."""
    denied = _assert_client_or_guest(request)
    if denied is not None:
        return denied

    try:
        menu_item_id, modifier_ids, quantity, replace_venue = _parse_cart_add_payload(
            request
        )
        if not request.user.is_authenticated:
            guest_line = add_to_guest_cart(
                request.session,
                menu_item_id=menu_item_id,
                modifier_ids=modifier_ids,
                quantity=quantity,
                replace_venue=replace_venue,
            )
            total_count = get_guest_cart_items_count(request.session)
            msg = f"Позицію «{guest_line['item_name']}» додано до кошика."
            if is_ajax_request(request):
                return json_ok(
                    {
                        "cart_item_id": guest_line["line_id"],
                        "quantity": guest_line["quantity"],
                        "cart_items_count": total_count,
                        "venue_id": guest_line["venue_id"],
                        "cart_url": reverse("orders:cart"),
                    },
                    message=msg,
                )
            messages.success(request, msg)
            return _safe_cart_redirect(request)

        cart_item = add_to_cart(
            request.user,
            menu_item_id=menu_item_id,
            modifier_ids=modifier_ids,
            quantity=quantity,
            replace_venue=replace_venue,
        )
    except DomainError as exc:
        if is_ajax_request(request):
            return json_domain_error(exc)
        messages.error(request, exc.message)
        return _safe_cart_redirect(request)

    total_count = _cart_items_total_count(request.user)
    msg = f"Позицію «{cart_item.menu_item.name}» додано до кошика."
    if is_ajax_request(request):
        return json_ok(
            {
                "cart_item_id": cart_item.pk,
                "quantity": cart_item.quantity,
                "cart_items_count": total_count,
                "venue_id": cart_item.cart.venue_id,
                "cart_url": reverse("orders:cart"),
            },
            message=msg,
        )

    messages.success(request, msg)
    return _safe_cart_redirect(request)


@require_POST
def cart_item_update_view(request: HttpRequest, cart_item_id: int) -> HttpResponse:
    """Update quantity of a cart item (or delete when quantity reaches 0)."""
    denied = _assert_client_or_guest(request)
    if denied is not None:
        return denied

    raw_qty = None
    if request.content_type and "application/json" in request.content_type:
        try:
            payload = json.loads(request.body.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return json_error("invalid_json", "Некоректний формат JSON-запиту.", status=400)
        if not isinstance(payload, dict):
            return json_error("invalid_json", "Тіло JSON-запиту має бути об'єктом.", status=400)
        raw_qty = payload.get("quantity")
    else:
        raw_qty = request.POST.get("quantity")

    try:
        if isinstance(raw_qty, bool):
            raise ValueError("bool is not a valid quantity")
        quantity = int(raw_qty) if raw_qty is not None else -1
        if not request.user.is_authenticated:
            updated_guest = update_guest_cart_item(
                request.session,
                line_id=cart_item_id,
                quantity=quantity,
            )
            msg = (
                "Кількість оновлено."
                if updated_guest is not None
                else "Позицію видалено з кошика."
            )
            if is_ajax_request(request):
                return json_ok(
                    {
                        "cart_item_id": cart_item_id,
                        "quantity": updated_guest["quantity"] if updated_guest is not None else 0,
                        "cart_items_count": get_guest_cart_items_count(request.session),
                    },
                    message=msg,
                )
            messages.success(request, msg)
            return redirect("orders:cart")

        updated = update_cart_item_quantity(
            request.user,
            cart_item_id=cart_item_id,
            quantity=quantity,
        )
    except (ValueError, TypeError):
        err = ValidationFailed("Вкажіть коректну кількість.")
        if is_ajax_request(request):
            return json_domain_error(err)
        messages.error(request, err.message)
        return redirect("orders:cart")
    except DomainError as exc:
        if is_ajax_request(request):
            return json_domain_error(exc)
        messages.error(request, exc.message)
        return redirect("orders:cart")

    msg = "Кількість оновлено." if updated is not None else "Позицію видалено з кошика."
    if is_ajax_request(request):
        return json_ok(
            {
                "cart_item_id": cart_item_id,
                "quantity": updated.quantity if updated is not None else 0,
                "cart_items_count": _cart_items_total_count(request.user),
            },
            message=msg,
        )
    messages.success(request, msg)
    return redirect("orders:cart")


@require_POST
def cart_item_remove_view(request: HttpRequest, cart_item_id: int) -> HttpResponse:
    """Remove a single line from the client's or guest's cart."""
    denied = _assert_client_or_guest(request)
    if denied is not None:
        return denied

    try:
        if not request.user.is_authenticated:
            remove_guest_cart_item(request.session, line_id=cart_item_id)
            total_count = get_guest_cart_items_count(request.session)
        else:
            remove_cart_item(request.user, cart_item_id=cart_item_id)
            total_count = _cart_items_total_count(request.user)
    except DomainError as exc:
        if is_ajax_request(request):
            return json_domain_error(exc)
        messages.error(request, exc.message)
        return redirect("orders:cart")

    if is_ajax_request(request):
        return json_ok(
            {"cart_items_count": total_count},
            message="Позицію видалено з кошика.",
        )
    messages.success(request, "Позицію видалено з кошика.")
    return redirect("orders:cart")


@require_POST
def cart_clear_view(request: HttpRequest) -> HttpResponse:
    """Clear all items from the client's or guest's cart."""
    denied = _assert_client_or_guest(request)
    if denied is not None:
        return denied

    if not request.user.is_authenticated:
        clear_guest_cart(request.session)
    else:
        clear_cart(request.user)
    if is_ajax_request(request):
        return json_ok({"cart_items_count": 0}, message="Кошик очищено.")
    messages.success(request, "Кошик очищено.")
    return redirect("orders:cart")


# ---------------------------------------------------------------------------
# Checkout Views
# ---------------------------------------------------------------------------


@role_required(UserRole.CLIENT)
@require_POST
def checkout_update_address_view(request: HttpRequest) -> HttpResponse:
    """Update delivery coordinates on the checkout screen and recalculate quote."""
    form = CatalogAddressForm(request.POST)
    if not form.is_valid():
        msg = (
            form.non_field_errors()[0]
            if form.non_field_errors()
            else "Оберіть точку адреси доставки на карті."
        )
        messages.error(request, msg)
        return redirect("orders:checkout")

    lat = form.cleaned_data["delivery_lat"]
    lng = form.cleaned_data["delivery_lng"]
    address_text = (form.cleaned_data.get("delivery_address_text") or "").strip()

    try:
        profile = update_client_delivery_address(
            request.user,
            delivery_lat=lat,
            delivery_lng=lng,
            delivery_address_text=address_text,
        )
    except DomainError as exc:
        messages.error(request, exc.message)
        return redirect("orders:checkout")

    request.session[SESSION_LAT_KEY] = str(profile.delivery_lat)
    request.session[SESSION_LNG_KEY] = str(profile.delivery_lng)
    request.session[SESSION_ADDR_KEY] = profile.delivery_address_text
    messages.success(request, "Адресу доставки оновлено. Вартість доставки перераховано.")
    return redirect("orders:checkout")


def _render_checkout_page(
    request: HttpRequest,
    *,
    form: CheckoutForm | None = None,
    quote=None,
    blocking_error: str | None = None,
    blocking_code: str | None = None,
    quote_changed_details: dict[str, Any] | None = None,
) -> HttpResponse:
    cart = get_or_create_cart(request.user)
    summary = build_cart_summary(cart)
    lat, lng, addr_text = _resolve_client_address_for_checkout(request)
    address_form = CatalogAddressForm(
        initial={
            "delivery_lat": lat,
            "delivery_lng": lng,
            "delivery_address_text": addr_text,
        },
        auto_id="id_addr_%s",
    )
    platform_settings = PlatformSettings.load()
    return render(
        request,
        "orders/checkout.html",
        {
            "form": form,
            "quote": quote,
            "summary": summary,
            "address_form": address_form,
            "client_lat": lat,
            "client_lng": lng,
            "client_address_text": addr_text,
            "blocking_error": blocking_error,
            "blocking_code": blocking_code,
            "quote_changed_details": quote_changed_details,
            "max_delivery_distance_km": platform_settings.max_delivery_distance_km,
        },
    )


@role_required(UserRole.CLIENT)
def checkout_view(request: HttpRequest) -> HttpResponse:
    """Checkout GET (prepare quote + token) and POST (validate fingerprint + create order)."""
    if request.method == "POST":
        form = CheckoutForm(request.POST, user=request.user)
        if form.is_valid():
            cd = form.cleaned_data
            try:
                order, created = create_order_from_cart(
                    request.user,
                    checkout_token=cd["checkout_token"],
                    payment_method=cd["payment_method"],
                    address_lat=cd["delivery_lat"],
                    address_lng=cd["delivery_lng"],
                    address_text=cd["delivery_address_text"],
                    delivery_entrance=cd["delivery_entrance"],
                    delivery_floor=cd["delivery_floor"],
                    delivery_apartment=cd["delivery_apartment"],
                    delivery_intercom=cd["delivery_intercom"],
                    contact_phone=cd["contact_phone"],
                    comment=cd["customer_comment"],
                    courier_comment=cd["courier_comment"],
                    cash_change_from=cd.get("cash_change_from"),
                    session=request.session,
                )
            except QuoteChangedError as exc:
                if is_ajax_request(request):
                    return json_domain_error(exc)
                messages.warning(request, exc.message)
                # Generate a fresh quote & token so the client can explicitly re-confirm.
                try:
                    prepared = prepare_checkout(
                        request.user,
                        request.session,
                        delivery_lat=cd["delivery_lat"],
                        delivery_lng=cd["delivery_lng"],
                        delivery_address_text=cd["delivery_address_text"],
                    )
                except DomainError as prep_exc:
                    return _render_checkout_page(
                        request,
                        blocking_error=prep_exc.message,
                        blocking_code=prep_exc.code,
                    )
                refreshed_form = CheckoutForm(
                    initial={
                        "checkout_token": prepared.checkout_token,
                        "delivery_lat": prepared.quote.delivery_lat,
                        "delivery_lng": prepared.quote.delivery_lng,
                        "delivery_address_text": cd["delivery_address_text"],
                        "delivery_entrance": cd["delivery_entrance"],
                        "delivery_floor": cd["delivery_floor"],
                        "delivery_apartment": cd["delivery_apartment"],
                        "delivery_intercom": cd["delivery_intercom"],
                        "contact_phone": cd["contact_phone"],
                        "payment_method": cd["payment_method"],
                        "cash_change_from": cd.get("cash_change_from"),
                        "customer_comment": cd["customer_comment"],
                        "courier_comment": cd["courier_comment"],
                    },
                    user=request.user,
                )
                return _render_checkout_page(
                    request,
                    form=refreshed_form,
                    quote=prepared.quote,
                    quote_changed_details=exc.details,
                )
            except DomainError as exc:
                if is_ajax_request(request):
                    return json_domain_error(exc)
                try:
                    prepared = prepare_checkout(request.user, request.session)
                except DomainError as prep_exc:
                    return _render_checkout_page(
                        request,
                        blocking_error=prep_exc.message,
                        blocking_code=prep_exc.code,
                    )
                messages.error(request, exc.message)
                refreshed_form = CheckoutForm(
                    initial={
                        "checkout_token": prepared.checkout_token,
                        "delivery_lat": prepared.quote.delivery_lat,
                        "delivery_lng": prepared.quote.delivery_lng,
                        "delivery_address_text": cd["delivery_address_text"],
                        "delivery_entrance": cd["delivery_entrance"],
                        "delivery_floor": cd["delivery_floor"],
                        "delivery_apartment": cd["delivery_apartment"],
                        "delivery_intercom": cd["delivery_intercom"],
                        "contact_phone": cd["contact_phone"],
                        "payment_method": cd["payment_method"],
                        "cash_change_from": cd.get("cash_change_from"),
                        "customer_comment": cd["customer_comment"],
                        "courier_comment": cd["courier_comment"],
                    },
                    user=request.user,
                )
                return _render_checkout_page(
                    request,
                    form=refreshed_form,
                    quote=prepared.quote,
                )

            detail_url = reverse("orders:detail", kwargs={"order_id": order.pk})
            if is_ajax_request(request):
                return json_ok(
                    {
                        "order_id": order.pk,
                        "created": created,
                        "redirect_url": detail_url,
                    },
                    message=f"Замовлення №{order.pk} оформлено.",
                )
            if created:
                messages.success(
                    request,
                    f"Замовлення №{order.pk} успішно оформлено! Очікуйте підтвердження закладу.",
                )
            return redirect("orders:detail", order_id=order.pk)

        # Form validation failed: re-render with current quote & field errors.
        if is_ajax_request(request):
            first_error = (
                next(iter(form.errors.values()))[0]
                if form.errors
                else "Перевірте заповнення форми оформлення."
            )
            return json_error("validation_failed", first_error, status=400)

        try:
            prepared = prepare_checkout(request.user, request.session)
        except DomainError as prep_exc:
            return _render_checkout_page(
                request,
                blocking_error=prep_exc.message,
                blocking_code=prep_exc.code,
            )

        # Keep field errors visible while supplying a fresh valid checkout_token & quote.
        bound_data = request.POST.copy()
        bound_data["checkout_token"] = str(prepared.checkout_token)
        bound_data["delivery_lat"] = str(prepared.quote.delivery_lat)
        bound_data["delivery_lng"] = str(prepared.quote.delivery_lng)
        rebound_form = CheckoutForm(bound_data, user=request.user)
        rebound_form.is_valid()
        return _render_checkout_page(
            request,
            form=rebound_form,
            quote=prepared.quote,
        )

    # GET checkout
    cart = get_or_create_cart(request.user)
    if cart.venue_id is None or not cart.items.exists():
        messages.info(request, "Ваш кошик порожній. Додайте позиції з меню закладу.")
        return redirect("orders:cart")

    try:
        prepared = prepare_checkout(request.user, request.session)
    except DomainError as exc:
        return _render_checkout_page(
            request,
            blocking_error=exc.message,
            blocking_code=exc.code,
        )

    form = CheckoutForm(
        initial={
            "checkout_token": prepared.checkout_token,
            "delivery_lat": prepared.quote.delivery_lat,
            "delivery_lng": prepared.quote.delivery_lng,
            "delivery_address_text": prepared.quote.delivery_address_text,
            "payment_method": PaymentMethod.CASH,
        },
        user=request.user,
    )
    return _render_checkout_page(
        request,
        form=form,
        quote=prepared.quote,
    )


# ---------------------------------------------------------------------------
# Client Order History & Order Detail Views
# ---------------------------------------------------------------------------


@role_required(UserRole.CLIENT)
@require_GET
def order_history_view(request: HttpRequest) -> HttpResponse:
    """List the authenticated client's orders newest-first with pagination (Г7)."""
    orders_qs = (
        Order.objects.filter(client=request.user)
        .select_related("venue", "venue__category", "venue_review", "courier_review")
        .prefetch_related("items")
        .order_by("-created_at", "-id")
    )
    paginator = Paginator(orders_qs, 20)
    page_obj = paginator.get_page(request.GET.get("page"))
    return render(
        request,
        "orders/order_history.html",
        {"orders": page_obj.object_list, "page_obj": page_obj},
    )


@role_required(UserRole.CLIENT)
@require_POST
def order_reorder_view(request: HttpRequest, order_id: int) -> HttpResponse:
    """Copy available items from a past order into the client's cart (Б1)."""
    try:
        result = reorder_to_cart(request.user, order_id=order_id)
    except DomainError as exc:
        if exc.http_status == 403:
            raise PermissionDenied(exc.message) from exc
        if exc.http_status == 404:
            raise Http404(exc.message) from exc
        messages.error(request, exc.message)
        return redirect("orders:detail", order_id=order_id)

    skipped = result["skipped_items"]
    if skipped:
        messages.warning(
            request,
            f"Додано позицій із «{result['venue_name']}»: {result['added_count']}. "
            f"Недоступні позиції пропущено: {', '.join(skipped)}.",
        )
    else:
        messages.success(
            request,
            f"Усі позиції із «{result['venue_name']}» ({result['added_count']}) перенесено до кошика!",
        )
    return redirect("orders:cart")


def _extract_reason_text(request: HttpRequest) -> str:
    """Extract optional or mandatory reason_text from either JSON or HTML form POST."""
    if request.content_type and "application/json" in request.content_type:
        try:
            body = json.loads(request.body.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValidationFailed("Некоректний формат JSON-запиту.") from exc
        if not isinstance(body, dict):
            raise ValidationFailed("Некоректний формат JSON-запиту.")
        raw = body.get("reason_text", "")
        return str(raw) if raw is not None else ""
    return request.POST.get("reason_text", "")


@role_required(UserRole.CLIENT)
@require_GET
def order_detail_view(request: HttpRequest, order_id: int) -> HttpResponse:
    """Display immutable snapshot details and live status tracking of a client order."""
    items_qs = OrderItem.objects.prefetch_related("modifiers").order_by("id")
    order_qs = Order.objects.select_related(
        "venue",
        "venue__category",
        "courier__user",
    ).prefetch_related(Prefetch("items", queryset=items_qs))

    order = get_object_or_404(order_qs, pk=order_id)
    if order.client_id != request.user.pk:
        raise PermissionDenied("Недостатньо прав для перегляду чужого замовлення.")

    # Lazy timeout check after ownership verification so an expired order immediately
    # renders its cancelled state without letting other clients mutate unowned orders.
    if order.status in TIMEOUT_ELIGIBLE_STATUSES:
        if expire_order_if_overdue(order_id) is not None:
            order = get_object_or_404(order_qs, pk=order_id)

    ready_label = None
    if order.status in READY_DISPLAY_STATUSES:
        ready_label = (
            "Готове до видачі" if order.ready_at is not None else "Готується"
        )

    status_steps = [
        (OrderStatus.PENDING_PARTNER, "Очікує підтвердження"),
        (OrderStatus.PROCESSING, "В обробці"),
        (OrderStatus.COURIER_ASSIGNED, "Кур'єр призначений"),
        (OrderStatus.IN_DELIVERY, "В дорозі"),
        (OrderStatus.DELIVERED, "Доставлено"),
    ]
    step_order = [code for code, _label in status_steps]
    current_step_index = (
        step_order.index(order.status) if order.status in step_order else -1
    )

    from datetime import timedelta
    from django.utils import timezone as dj_timezone
    from orders.services import get_courier_search_deadline, get_order_sla_info

    platform_settings = PlatformSettings.load()
    now_dt = dj_timezone.now()
    is_final = order.status in FINAL_STATUSES
    is_active_delivery = order.status in {OrderStatus.COURIER_ASSIGNED, OrderStatus.IN_DELIVERY}
    show_delivery_pin = (
        order.status == OrderStatus.IN_DELIVERY and platform_settings.require_delivery_pin
    )

    confirm_deadline_iso = (
        (order.created_at + timedelta(minutes=platform_settings.partner_confirm_timeout_min)).isoformat()
        if order.status == OrderStatus.PENDING_PARTNER
        else None
    )
    search_dl = (
        get_courier_search_deadline(order, platform_settings)
        if order.status == OrderStatus.PROCESSING
        else None
    )
    search_deadline_iso = search_dl.isoformat() if search_dl is not None else None
    estimated_ready_dt = (
        order.confirmed_at + timedelta(minutes=order.estimated_prep_minutes)
        if (
            order.confirmed_at is not None
            and order.estimated_prep_minutes is not None
            and order.ready_at is None
            and order.status in READY_DISPLAY_STATUSES
        )
        else None
    )
    sla_info = get_order_sla_info(order, platform_settings, now=now_dt)
    transitions = list(order.transitions.select_related("actor").order_by("created_at", "id"))
    from orders.models import CourierReview, OrderFeedback, VenueReview
    from orders.review_selectors import get_courier_rating_summary

    feedback = OrderFeedback.objects.filter(order=order).first()
    venue_review = VenueReview.objects.filter(order=order).first()
    courier_review = CourierReview.objects.filter(order=order).first()
    courier_rating_summary = (
        get_courier_rating_summary(order.courier) if order.courier_id is not None else None
    )

    return render(
        request,
        "orders/order_detail.html",
        {
            "order": order,
            "is_final": is_final,
            "is_active_delivery": is_active_delivery,
            "show_delivery_pin": show_delivery_pin,
            "can_cancel": order.status == OrderStatus.PENDING_PARTNER,
            "ready_label": ready_label,
            "status_steps": status_steps,
            "current_step_index": current_step_index,
            "confirm_deadline_iso": confirm_deadline_iso,
            "search_deadline_iso": search_deadline_iso,
            "estimated_ready_dt": estimated_ready_dt,
            "server_now_iso": now_dt.isoformat(),
            "sla_info": sla_info,
            "transitions": transitions,
            "feedback": feedback,
            "venue_review": venue_review,
            "courier_review": courier_review,
            "courier_rating_summary": courier_rating_summary,
            "poll_url": reverse("orders:status_poll", kwargs={"order_id": order.pk}),
        },
    )


@role_required(UserRole.CLIENT, json_only=True)
@require_GET
def order_status_poll_view(request: HttpRequest, order_id: int) -> HttpResponse:
    """Lightweight JSON polling endpoint (`/orders/<id>/status/`) for client tracking."""
    try:
        payload = get_client_order_status_payload(order_id, request.user)
    except PermissionDenied:
        return json_error(
            "forbidden",
            "Недостатньо прав для перегляду чужого замовлення.",
            status=403,
        )
    if payload is None:
        return json_error("not_found", "Замовлення не знайдено.", status=404)
    return json_ok(payload)


@role_required(UserRole.CLIENT)
@require_POST
def order_cancel_by_client_view(request: HttpRequest, order_id: int) -> HttpResponse:
    """Allow the client to cancel their order strictly before partner confirmation (T3)."""
    try:
        reason_text = _extract_reason_text(request)
        cancel_order_by_client(order_id, request.user, reason_text=reason_text)
    except DomainError as exc:
        if is_ajax_request(request):
            return json_domain_error(exc)
        if exc.http_status == 403:
            raise PermissionDenied(exc.message)
        messages.error(request, exc.message)
        return redirect("orders:detail", order_id=order_id)

    msg = f"Замовлення №{order_id} скасовано."
    if is_ajax_request(request):
        payload = get_client_order_status_payload(order_id, request.user)
        return json_ok(payload, message=msg)
    messages.success(request, msg)
    return redirect("orders:detail", order_id=order_id)


@role_required(UserRole.CLIENT)
@require_POST
def order_feedback_view(request: HttpRequest, order_id: int) -> HttpResponse:
    """Record one-click post-delivery quality confirmation (G3)."""
    from orders.feedback_services import submit_order_feedback

    order_row = Order.objects.only("id", "client_id").filter(pk=order_id).first()
    if order_row is None:
        raise Http404("Замовлення не знайдено.")
    if order_row.client_id != request.user.pk:
        raise PermissionDenied("Недостатньо прав для оцінки чужого замовлення.")

    verdict = (request.POST.get("verdict") or "").strip().lower()
    if verdict not in {"ok", "issue"}:
        messages.error(request, "Оберіть варіант оцінки доставки.")
        return redirect("orders:detail", order_id=order_id)
    is_satisfied = verdict == "ok"
    comment = (request.POST.get("comment") or "").strip()
    try:
        submit_order_feedback(
            order_id,
            request.user,
            is_satisfied=is_satisfied,
            comment=comment,
        )
    except DomainError as exc:
        if exc.http_status == 403:
            raise PermissionDenied(exc.message)
        messages.error(request, exc.message)
        return redirect("orders:detail", order_id=order_id)

    if is_satisfied:
        messages.success(request, "Дякуємо за підтвердження! Раді, що замовлення доставлено чудово.")
        return redirect("orders:detail", order_id=order_id)

    messages.info(
        request,
        "Ми зафіксували сигнал про проблему. Опишіть деталі нижче, щоб адміністратор допоміг.",
    )
    return redirect(f"{reverse('core:support_list')}?category=delivery_quality&order_id={order_id}")


@role_required(UserRole.CLIENT)
@require_POST
def order_review_submit_view(request: HttpRequest, order_id: int) -> HttpResponse:
    """Submit 1–5 star ratings and optional text reviews for venue and/or courier."""
    from orders.review_services import submit_order_reviews

    if request.content_type and "application/json" in request.content_type:
        try:
            body = json.loads(request.body.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return json_error("invalid_json", "Некоректний формат JSON-запиту.", status=400)
        if not isinstance(body, dict):
            return json_error("invalid_json", "Тіло JSON-запиту має бути об'єктом.", status=400)
        venue_rating = body.get("venue_rating")
        venue_comment = str(body.get("venue_comment") or "")
        courier_rating = body.get("courier_rating")
        courier_comment = str(body.get("courier_comment") or "")
    else:
        venue_rating = request.POST.get("venue_rating")
        venue_comment = request.POST.get("venue_comment", "")
        courier_rating = request.POST.get("courier_rating")
        courier_comment = request.POST.get("courier_comment", "")

    try:
        created = submit_order_reviews(
            order_id,
            request.user,
            venue_rating=venue_rating,
            venue_comment=venue_comment,
            courier_rating=courier_rating,
            courier_comment=courier_comment,
        )
    except DomainError as exc:
        if is_ajax_request(request):
            return json_domain_error(exc)
        if exc.http_status == 403:
            raise PermissionDenied(exc.message)
        messages.error(request, exc.message)
        return redirect("orders:detail", order_id=order_id)

    msg = "Дякуємо за ваш відгук! Оцінку збережено."
    if is_ajax_request(request):
        return json_ok(
            {
                "venue_review_id": created["venue_review"].pk if created["venue_review"] else None,
                "courier_review_id": created["courier_review"].pk if created["courier_review"] else None,
            },
            message=msg,
        )
    messages.success(request, msg)
    return redirect("orders:detail", order_id=order_id)


# ---------------------------------------------------------------------------
# Partner Order Dashboard, Polling & Action Views (Stage 4)
# ---------------------------------------------------------------------------


def _get_partner_venue(user) -> Venue | None:
    return Venue.objects.filter(owner=user).select_related("category").first()


@role_required(UserRole.PARTNER)
@verified_required
@require_GET
def partner_dashboard_view(request: HttpRequest) -> HttpResponse:
    """Partner order dashboard showing incoming, active, and recent history orders."""
    venue = _get_partner_venue(request.user)
    if venue is None:
        return render(
            request,
            "orders/partner_dashboard.html",
            {
                "venue": None,
                "incoming": [],
                "active": [],
                "history": [],
                "poll_url": None,
                "partner_confirm_timeout_min": PlatformSettings.load().partner_confirm_timeout_min,
            },
        )

    buckets = get_partner_orders_for_dashboard(venue)
    platform_settings = PlatformSettings.load()
    visibility_checklist = get_partner_visibility_checklist(venue, request.user)
    from orders.review_selectors import get_venue_rating_summary, get_venue_reviews

    venue_rating_summary = get_venue_rating_summary(venue, include_distribution=True)
    recent_venue_reviews = get_venue_reviews(venue, limit=6)
    return render(
        request,
        "orders/partner_dashboard.html",
        {
            "venue": venue,
            "incoming": buckets["incoming"],
            "active": buckets["active"],
            "history": buckets["history"],
            "visibility_checklist": visibility_checklist,
            "venue_rating_summary": venue_rating_summary,
            "recent_venue_reviews": recent_venue_reviews,
            "poll_url": reverse("orders:partner_orders_poll"),
            "partner_confirm_timeout_min": platform_settings.partner_confirm_timeout_min,
        },
    )


@role_required(UserRole.PARTNER)
@verified_required
@require_GET
def partner_order_history_view(request: HttpRequest) -> HttpResponse:
    """Full searchable & paginated partner order archive (`/partner/orders/history/`, Г7)."""
    venue = _get_partner_venue(request.user)
    if venue is None:
        messages.info(request, "Спочатку заповніть профіль закладу.")
        return redirect("catalog:partner_profile")

    search_q = (request.GET.get("q") or "").strip()
    status_filter = (request.GET.get("status") or "").strip()

    items_qs = OrderItem.objects.prefetch_related("modifiers").order_by("id")
    qs = (
        Order.objects.filter(venue=venue)
        .select_related("client", "courier__user")
        .prefetch_related(Prefetch("items", queryset=items_qs))
        .order_by("-created_at", "-id")
    )
    if status_filter and status_filter in OrderStatus.values:
        qs = qs.filter(status=status_filter)
    if search_q:
        clean_num = search_q.lstrip("#№").strip()
        parsed_pk = int(clean_num) if clean_num.isdigit() else None
        if parsed_pk is not None and 1 <= parsed_pk <= 9223372036854775807:
            qs = qs.filter(Q(pk=parsed_pk) | Q(client__full_name__icontains=search_q))
        else:
            qs = qs.filter(
                Q(client__full_name__icontains=search_q)
                | Q(delivery_address_text__icontains=search_q)
            )

    paginator = Paginator(qs, 20)
    page_obj = paginator.get_page(request.GET.get("page"))

    return render(
        request,
        "orders/partner_history.html",
        {
            "venue": venue,
            "orders": page_obj.object_list,
            "page_obj": page_obj,
            "search_q": search_q,
            "status_filter": status_filter,
            "status_choices": OrderStatus.choices,
        },
    )


@role_required(UserRole.PARTNER, json_only=True)
@verified_required(json_only=True)
@require_GET
def partner_orders_poll_view(request: HttpRequest) -> HttpResponse:
    """Lightweight JSON polling endpoint (`/partner/orders/poll/`) for partner dashboard."""
    venue = _get_partner_venue(request.user)
    if venue is None:
        return json_ok(
            {
                "venue_id": None,
                "counts": {"incoming": 0, "active": 0, "history": 0},
                "incoming": [],
                "active": [],
                "history": [],
            }
        )
    payload = get_partner_orders_poll_payload(venue)
    return json_ok(payload)


@role_required(UserRole.PARTNER)
@verified_required
@require_POST
def partner_order_confirm_view(request: HttpRequest, order_id: int) -> HttpResponse:
    """Partner confirms an incoming order (T1) with optional estimated prep time."""
    raw_prep = None
    if request.content_type and "application/json" in request.content_type:
        try:
            body = json.loads(request.body.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return json_error("invalid_json", "Некоректний формат JSON-запиту.", status=400)
        if not isinstance(body, dict):
            return json_error("invalid_json", "Тіло JSON-запиту має бути об'єктом.", status=400)
        raw_prep = body.get("estimated_prep_minutes")
    else:
        raw_prep = request.POST.get("estimated_prep_minutes")

    try:
        log = confirm_order(
            order_id,
            request.user,
            estimated_prep_minutes=raw_prep,
        )
    except DomainError as exc:
        if is_ajax_request(request):
            return json_domain_error(exc)
        if exc.http_status == 403:
            raise PermissionDenied(exc.message)
        messages.error(request, exc.message)
        return redirect("orders:partner_dashboard")

    msg = f"Замовлення №{order_id} підтверджено та передано в чергу кур'єрів."
    if is_ajax_request(request):
        return json_ok(
            {"order_id": order_id, "status": log.to_status},
            message=msg,
        )
    messages.success(request, msg)
    return redirect("orders:partner_dashboard")


@role_required(UserRole.PARTNER)
@verified_required
@require_POST
def partner_order_reject_view(request: HttpRequest, order_id: int) -> HttpResponse:
    """Partner rejects a pending_partner order with mandatory reason (T2)."""
    try:
        reason_text = _extract_reason_text(request)
        log = reject_order(order_id, request.user, reason_text=reason_text)
    except DomainError as exc:
        if is_ajax_request(request):
            return json_domain_error(exc)
        if exc.http_status == 403:
            raise PermissionDenied(exc.message)
        messages.error(request, exc.message)
        return redirect("orders:partner_dashboard")

    msg = f"Замовлення №{order_id} відхилено."
    if is_ajax_request(request):
        return json_ok(
            {"order_id": order_id, "status": log.to_status},
            message=msg,
        )
    messages.success(request, msg)
    return redirect("orders:partner_dashboard")


@role_required(UserRole.PARTNER)
@verified_required
@require_POST
def partner_order_ready_view(request: HttpRequest, order_id: int) -> HttpResponse:
    """Partner marks an order ready for courier pickup (`ready_at`, no status change)."""
    try:
        order = mark_order_ready(order_id, request.user)
    except DomainError as exc:
        if is_ajax_request(request):
            return json_domain_error(exc)
        if exc.http_status == 403:
            raise PermissionDenied(exc.message)
        messages.error(request, exc.message)
        return redirect("orders:partner_dashboard")

    msg = f"Замовлення №{order_id} позначено як готове до видачі."
    if is_ajax_request(request):
        return json_ok(
            {
                "order_id": order.pk,
                "status": order.status,
                "is_ready": order.ready_at is not None,
                "ready_at": (
                    to_kyiv(order.ready_at).strftime("%d.%m.%Y %H:%M")
                    if order.ready_at
                    else None
                ),
            },
            message=msg,
        )
    messages.success(request, msg)
    return redirect("orders:partner_dashboard")


@role_required(UserRole.PARTNER)
@verified_required
@require_POST
def partner_order_cancel_view(request: HttpRequest, order_id: int) -> HttpResponse:
    """Partner cancels an order before courier pickup with mandatory reason (T7 / T12)."""
    try:
        reason_text = _extract_reason_text(request)
        log = cancel_order_by_partner(order_id, request.user, reason_text=reason_text)
    except DomainError as exc:
        if is_ajax_request(request):
            return json_domain_error(exc)
        if exc.http_status == 403:
            raise PermissionDenied(exc.message)
        messages.error(request, exc.message)
        return redirect("orders:partner_dashboard")

    msg = f"Замовлення №{order_id} скасовано закладом."
    if is_ajax_request(request):
        return json_ok(
            {"order_id": order_id, "status": log.to_status},
            message=msg,
        )
    messages.success(request, msg)
    return redirect("orders:partner_dashboard")
