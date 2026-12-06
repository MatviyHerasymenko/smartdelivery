"""Views and JSON polling endpoints for courier queue, Online/Offline, and delivery execution."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET, require_POST

from accounts.models import CourierProfile, CourierTransportType, UserRole
from core.exceptions import DomainError, ValidationFailed
from core.http import is_ajax_request, json_domain_error, json_ok
from core.models import PlatformSettings
from core.permissions import role_required, verified_required
from core.timeutils import kyiv_now
from courier.selectors import (
    _get_courier_cash_on_hand,
    get_active_order,
    get_active_order_poll_payload,
    get_available_queue,
    get_courier_delivery_stats,
    get_failure_reason_choices,
    get_queue_poll_payload,
    serialize_queue_item,
)
from courier.services import (
    accept_order,
    deliver_order,
    fail_delivery,
    pickup_order,
    refuse_order,
    set_courier_online_status,
)
from finance.selectors import get_courier_balance
from orders.constants import OrderStatus, PaymentMethod
from orders.review_selectors import get_courier_rating_summary, get_courier_reviews


def _get_courier_profile(user) -> CourierProfile:
    """Fetch (or lazily initialize) the CourierProfile for a verified courier user."""
    profile, _ = CourierProfile.objects.select_related("user").get_or_create(
        user=user,
        defaults={"transport_type": CourierTransportType.FOOT},
    )
    return profile


def _extract_post_data(request: HttpRequest) -> dict[str, Any]:
    """Parse POST body from either JSON or standard HTML form encoding."""
    if request.content_type and "application/json" in request.content_type:
        try:
            body = json.loads(request.body.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValidationFailed("Некоректний формат JSON-запиту.") from exc
        if not isinstance(body, dict):
            raise ValidationFailed("Некоректний формат JSON-запиту.")
        return body
    return request.POST.dict()


def _parse_bool_flag(raw: Any, *, field_label: str) -> bool:
    """Parse boolean flag strictly from JSON bool or HTML form string."""
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int) and raw in (0, 1):
        return bool(raw)
    if raw is None:
        return False
    normalized = str(raw).strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off", ""}:
        return False
    raise ValidationFailed(f"Некоректне значення параметра «{field_label}».")


def _extract_optional_coords_from_query(
    request: HttpRequest,
) -> tuple[str | None, str | None]:
    raw_lat = request.GET.get("lat")
    raw_lng = request.GET.get("lng")
    lat_val = raw_lat.strip() if raw_lat is not None and raw_lat.strip() != "" else None
    lng_val = raw_lng.strip() if raw_lng is not None and raw_lng.strip() != "" else None
    return lat_val, lng_val


def _handle_domain_error(
    request: HttpRequest,
    exc: DomainError,
    *,
    redirect_to: str,
) -> HttpResponse:
    if is_ajax_request(request):
        return json_domain_error(exc)
    if exc.http_status == 403:
        raise PermissionDenied(exc.message)
    messages.error(request, exc.message)
    return redirect(redirect_to)


# ---------------------------------------------------------------------------
# Queue Screen & Polling
# ---------------------------------------------------------------------------


@role_required(UserRole.COURIER)
@verified_required
@require_GET
def queue_view(request: HttpRequest) -> HttpResponse:
    """Main courier self-dispatch queue screen (`/courier/queue/`)."""
    profile = _get_courier_profile(request.user)
    platform_settings = PlatformSettings.load()
    lat_param, lng_param = _extract_optional_coords_from_query(request)

    try:
        queue_items = get_available_queue(
            profile,
            courier_lat=lat_param,
            courier_lng=lng_param,
        )
    except ValidationFailed as exc:
        messages.warning(request, exc.message)
        lat_param, lng_param = None, None
        queue_items = get_available_queue(profile)

    active_order = get_active_order(profile)
    cash_on_hand = _get_courier_cash_on_hand(profile)
    cash_limit = platform_settings.courier_cash_limit
    cash_limit_reached = cash_on_hand >= cash_limit
    initial_payload = {
        "is_online": profile.is_online,
        "has_active_order": active_order is not None,
        "active_order_id": active_order.pk if active_order else None,
        "active_order_url": reverse("courier:active_order"),
        "cash_on_hand": f"{cash_on_hand:.2f}",
        "courier_cash_limit": f"{cash_limit:.2f}",
        "cash_limit_reached": cash_limit_reached,
        "count": len(queue_items),
        "orders": [
            serialize_queue_item(
                item,
                platform_settings=platform_settings,
            )
            for item in queue_items
        ],
    }

    today_kyiv = kyiv_now().date()
    today_stats = get_courier_delivery_stats(
        profile,
        date_from=today_kyiv,
        date_to=today_kyiv + timedelta(days=1),
    )
    courier_rating_summary = get_courier_rating_summary(profile)

    return render(
        request,
        "courier/queue.html",
        {
            "profile": profile,
            "active_order": active_order,
            "queue_items": queue_items,
            "cash_on_hand": cash_on_hand,
            "courier_cash_limit": cash_limit,
            "cash_limit_reached": cash_limit_reached,
            "courier_search_timeout_min": platform_settings.courier_search_timeout_min,
            "today_stats": today_stats,
            "courier_rating_summary": courier_rating_summary,
            "courier_lat": lat_param,
            "courier_lng": lng_param,
            "poll_url": reverse("courier:queue_poll"),
            "toggle_online_url": reverse("courier:toggle_online"),
            "initial_queue_payload": initial_payload,
        },
    )


@role_required(UserRole.COURIER, json_only=True)
@verified_required(json_only=True)
@require_GET
def queue_poll_view(request: HttpRequest) -> HttpResponse:
    """Lightweight JSON polling endpoint (`/courier/queue/poll/`) for the courier queue."""
    profile = _get_courier_profile(request.user)
    lat_param, lng_param = _extract_optional_coords_from_query(request)
    try:
        payload = get_queue_poll_payload(
            profile,
            courier_lat=lat_param,
            courier_lng=lng_param,
        )
    except DomainError as exc:
        return json_domain_error(exc)
    return json_ok(payload)


# ---------------------------------------------------------------------------
# Active Order Screen & Polling
# ---------------------------------------------------------------------------


@role_required(UserRole.COURIER)
@verified_required
@require_GET
def active_order_view(request: HttpRequest) -> HttpResponse:
    """Courier active delivery execution screen (`/courier/active/`)."""
    profile = _get_courier_profile(request.user)
    platform_settings = PlatformSettings.load()
    order = get_active_order(profile)
    initial_payload = get_active_order_poll_payload(profile, order=order)

    courier_balance = get_courier_balance(profile)
    cash_on_hand = _get_courier_cash_on_hand(profile)
    cash_limit = platform_settings.courier_cash_limit
    cash_limit_reached = cash_on_hand >= cash_limit
    today_kyiv = kyiv_now().date()
    today_stats = get_courier_delivery_stats(
        profile,
        date_from=today_kyiv,
        date_to=today_kyiv + timedelta(days=1),
    )

    is_assigned = order is not None and order.status == OrderStatus.COURIER_ASSIGNED
    is_in_delivery = order is not None and order.status == OrderStatus.IN_DELIVERY
    requires_cash_confirmation = (
        is_in_delivery
        and order is not None
        and order.payment_method == PaymentMethod.CASH
    )
    requires_pin_confirmation = (
        is_in_delivery
        and order is not None
        and platform_settings.require_delivery_pin
    )
    from orders.services import MAX_DELIVERY_PIN_ATTEMPTS

    pin_attempts_remaining = (
        max(0, MAX_DELIVERY_PIN_ATTEMPTS - order.delivery_pin_attempts)
        if order is not None
        else MAX_DELIVERY_PIN_ATTEMPTS
    )
    courier_rating_summary = get_courier_rating_summary(profile)

    return render(
        request,
        "courier/active_order.html",
        {
            "profile": profile,
            "order": order,
            "courier_balance": courier_balance,
            "cash_on_hand": cash_on_hand,
            "courier_cash_limit": cash_limit,
            "cash_limit_reached": cash_limit_reached,
            "today_stats": today_stats,
            "courier_rating_summary": courier_rating_summary,
            "is_assigned": is_assigned,
            "is_in_delivery": is_in_delivery,
            "requires_cash_confirmation": requires_cash_confirmation,
            "requires_pin_confirmation": requires_pin_confirmation,
            "pin_attempts_remaining": pin_attempts_remaining,
            "max_pin_attempts": MAX_DELIVERY_PIN_ATTEMPTS,
            "failure_reasons": get_failure_reason_choices(),
            "poll_url": reverse("courier:active_order_poll"),
            "toggle_online_url": reverse("courier:toggle_online"),
            "initial_active_payload": initial_payload,
        },
    )


@role_required(UserRole.COURIER, json_only=True)
@verified_required(json_only=True)
@require_GET
def active_order_poll_view(request: HttpRequest) -> HttpResponse:
    """Lightweight JSON polling endpoint (`/courier/active/poll/`) for active delivery."""
    profile = _get_courier_profile(request.user)
    payload = get_active_order_poll_payload(profile)
    return json_ok(payload)


# ---------------------------------------------------------------------------
# Courier Operational POST Actions
# ---------------------------------------------------------------------------


@role_required(UserRole.COURIER)
@verified_required
@require_POST
def toggle_online_view(request: HttpRequest) -> HttpResponse:
    """Switch courier between Online and Offline (`courier.services.set_courier_online_status`)."""
    profile = _get_courier_profile(request.user)
    try:
        data = _extract_post_data(request)
        if "is_online" in data and data["is_online"] is not None:
            target_online = _parse_bool_flag(data["is_online"], field_label="is_online")
        else:
            target_online = not profile.is_online
        updated_profile = set_courier_online_status(request.user, target_online)
    except DomainError as exc:
        return _handle_domain_error(request, exc, redirect_to="courier:queue")

    label = "Онлайн" if updated_profile.is_online else "Офлайн"
    msg = (
        "Ви перейшли у статус «Онлайн» і можете приймати замовлення."
        if updated_profile.is_online
        else "Ви перейшли у статус «Офлайн»."
    )
    if is_ajax_request(request):
        return json_ok(
            {
                "is_online": updated_profile.is_online,
                "label": label,
            },
            message=msg,
        )

    messages.success(request, msg)
    next_url = str(data.get("next", "") or "").strip()
    if next_url and url_has_allowed_host_and_scheme(
        url=next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(next_url)
    return redirect("courier:queue")


@role_required(UserRole.COURIER)
@verified_required
@require_POST
def accept_order_view(request: HttpRequest, order_id: int) -> HttpResponse:
    """T6: atomically accept an order from the queue."""
    try:
        log = accept_order(order_id, request.user)
    except DomainError as exc:
        return _handle_domain_error(request, exc, redirect_to="courier:queue")

    msg = f"Замовлення №{order_id} прийнято до виконання."
    active_url = reverse("courier:active_order")
    if is_ajax_request(request):
        return json_ok(
            {
                "order_id": order_id,
                "order_status": log.to_status,
                "redirect_url": active_url,
            },
            message=msg,
        )
    messages.success(request, msg)
    return redirect(active_url)


@role_required(UserRole.COURIER)
@verified_required
@require_POST
def refuse_order_view(request: HttpRequest, order_id: int) -> HttpResponse:
    """T10: courier refuses an assigned order before pickup (mandatory reason)."""
    try:
        data = _extract_post_data(request)
        reason_text = str(data.get("reason_text") or "")
        log = refuse_order(order_id, request.user, reason_text=reason_text)
    except DomainError as exc:
        return _handle_domain_error(request, exc, redirect_to="courier:active_order")

    msg = f"Ви відмовились від замовлення №{order_id}. Замовлення повернуто в чергу."
    queue_url = reverse("courier:queue")
    if is_ajax_request(request):
        return json_ok(
            {
                "order_id": order_id,
                "order_status": log.to_status,
                "redirect_url": queue_url,
            },
            message=msg,
        )
    messages.info(request, msg)
    return redirect(queue_url)


@role_required(UserRole.COURIER)
@verified_required
@require_POST
def pickup_order_view(request: HttpRequest, order_id: int) -> HttpResponse:
    """T11: courier confirms pickup at venue (allowed only after `ready_at`)."""
    try:
        log = pickup_order(order_id, request.user)
    except DomainError as exc:
        return _handle_domain_error(request, exc, redirect_to="courier:active_order")

    msg = f"Замовлення №{order_id} забрано у закладі. Прямуйте до клієнта."
    if is_ajax_request(request):
        profile = _get_courier_profile(request.user)
        payload = get_active_order_poll_payload(profile)
        payload["order_id"] = order_id
        payload["order_status"] = log.to_status
        return json_ok(payload, message=msg)
    messages.success(request, msg)
    return redirect("courier:active_order")


@role_required(UserRole.COURIER)
@verified_required
@require_POST
def deliver_order_view(request: HttpRequest, order_id: int) -> HttpResponse:
    """T13: courier confirms successful delivery (with cash & 4-digit PIN verification)."""
    try:
        data = _extract_post_data(request)
        cash_received = _parse_bool_flag(
            data.get("cash_received", False),
            field_label="cash_received",
        )
        raw_pin = data.get("delivery_pin")
        delivery_pin = str(raw_pin).strip() if raw_pin is not None else None
        require_pin = PlatformSettings.load().require_delivery_pin
        log = deliver_order(
            order_id,
            request.user,
            cash_received=cash_received,
            delivery_pin=delivery_pin,
            require_pin=require_pin,
        )
    except DomainError as exc:
        return _handle_domain_error(request, exc, redirect_to="courier:active_order")

    msg = f"Замовлення №{order_id} успішно доставлено!"
    queue_url = reverse("courier:queue")
    if is_ajax_request(request):
        return json_ok(
            {
                "order_id": order_id,
                "order_status": log.to_status,
                "redirect_url": queue_url,
            },
            message=msg,
        )
    messages.success(request, msg)
    return redirect(queue_url)


@role_required(UserRole.COURIER)
@verified_required
@require_POST
def fail_delivery_view(request: HttpRequest, order_id: int) -> HttpResponse:
    """T14: courier records a failed delivery with reason_code (+ comment for `other`)."""
    try:
        data = _extract_post_data(request)
        reason_code = str(data.get("reason_code") or "").strip()
        reason_text = str(data.get("reason_text") or "")
        log = fail_delivery(
            order_id,
            request.user,
            reason_code=reason_code,
            reason_text=reason_text,
        )
    except DomainError as exc:
        return _handle_domain_error(request, exc, redirect_to="courier:active_order")

    msg = f"Для замовлення №{order_id} зафіксовано невдалу доставку."
    queue_url = reverse("courier:queue")
    if is_ajax_request(request):
        return json_ok(
            {
                "order_id": order_id,
                "order_status": log.to_status,
                "redirect_url": queue_url,
            },
            message=msg,
        )
    messages.warning(request, msg)
    return redirect(queue_url)


@role_required(UserRole.COURIER)
@verified_required
@require_GET
def history_view(request: HttpRequest) -> HttpResponse:
    """Paginated completed deliveries history for the verified courier (`/courier/history/`, Г7)."""
    from orders.models import Order

    profile = _get_courier_profile(request.user)
    orders_qs = (
        Order.objects.filter(
            courier=profile,
            status__in=(OrderStatus.DELIVERED, OrderStatus.DELIVERY_FAILED),
        )
        .select_related("venue", "courier_review")
        .order_by("-closed_at", "-id")
    )
    paginator = Paginator(orders_qs, 20)
    page_obj = paginator.get_page(request.GET.get("page"))

    all_time_stats = get_courier_delivery_stats(profile)
    courier_balance = get_courier_balance(profile)
    cash_on_hand = _get_courier_cash_on_hand(profile)
    courier_rating_summary = get_courier_rating_summary(profile, include_distribution=True)
    recent_courier_reviews = get_courier_reviews(profile, limit=10)

    return render(
        request,
        "courier/history.html",
        {
            "profile": profile,
            "orders": page_obj.object_list,
            "page_obj": page_obj,
            "all_time_stats": all_time_stats,
            "courier_balance": courier_balance,
            "cash_on_hand": cash_on_hand,
            "courier_rating_summary": courier_rating_summary,
            "recent_courier_reviews": recent_courier_reviews,
        },
    )
