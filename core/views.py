"""Global HTTP error handlers (403, 404, 500) and internal support ticket views (C1)."""

from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.template import loader
from django.views.decorators.http import require_GET

from accounts.models import UserRole
from core.exceptions import DomainError, ValidationFailed
from core.geocoding import reverse_geocode, search_address
from core.http import is_ajax_request, json_error, json_ok
from core.models import SupportTicket, TicketCategory
from core.services import create_support_ticket


def _default_categories_for_role(role: str) -> list[tuple[str, str]]:
    if role == UserRole.COURIER:
        allowed = (
            TicketCategory.COURIER_EMERGENCY,
            TicketCategory.ORDER_STUCK,
            TicketCategory.FINANCE_QUESTION,
            TicketCategory.OTHER,
        )
    elif role == UserRole.PARTNER:
        allowed = (
            TicketCategory.PARTNER_ISSUE,
            TicketCategory.ORDER_STUCK,
            TicketCategory.FINANCE_QUESTION,
            TicketCategory.OTHER,
        )
    else:
        allowed = (
            TicketCategory.DELIVERY_QUALITY,
            TicketCategory.ORDER_STUCK,
            TicketCategory.DEBT_DISPUTE,
            TicketCategory.OTHER,
        )
    return [(cat.value, cat.label) for cat in allowed]


@login_required
def support_tickets_view(request: HttpRequest) -> HttpResponse:
    """Internal support ticket center for Clients, Partners, and Couriers (`/support/`)."""
    if not request.user.is_active:
        raise PermissionDenied("Обліковий запис деактивовано.")
    if request.user.role == UserRole.ADMIN and request.user.is_staff:
        return redirect("/admin/core/supportticket/")

    role_categories = _default_categories_for_role(request.user.role)
    prefill = {
        "category": (request.GET.get("category") or role_categories[0][0]).strip(),
        "order_id": (request.GET.get("order_id") or "").strip(),
        "debt_id": (request.GET.get("debt_id") or "").strip(),
        "subject": (request.GET.get("subject") or "").strip(),
        "message": "",
    }
    if not prefill["subject"] and prefill["category"] == TicketCategory.COURIER_EMERGENCY:
        prefill["subject"] = (
            f"Форс-мажор під час доставки замовлення №{prefill['order_id']}"
            if prefill["order_id"]
            else "Форс-мажор під час доставки"
        )
    elif not prefill["subject"] and prefill["category"] == TicketCategory.DEBT_DISPUTE:
        prefill["subject"] = (
            f"Оскарження заборгованості по замовленню №{prefill['order_id']}"
            if prefill["order_id"]
            else "Оскарження заборгованості"
        )
    elif not prefill["subject"] and prefill["category"] == TicketCategory.ORDER_STUCK:
        prefill["subject"] = (
            f"Затримка виконання замовлення №{prefill['order_id']}"
            if prefill["order_id"]
            else "Затримка виконання замовлення"
        )
    elif not prefill["subject"] and prefill["category"] == TicketCategory.DELIVERY_QUALITY:
        prefill["subject"] = (
            f"Проблема із замовленням №{prefill['order_id']}"
            if prefill["order_id"]
            else "Проблема із доставленим замовленням"
        )

    form_error = ""
    if request.method == "POST":
        raw_category = (request.POST.get("category") or TicketCategory.OTHER).strip()
        raw_subject = (request.POST.get("subject") or "").strip()
        raw_message = (request.POST.get("message") or "").strip()
        raw_order_id = (request.POST.get("order_id") or "").strip()
        raw_debt_id = (request.POST.get("debt_id") or "").strip()
        prefill = {
            "category": raw_category,
            "order_id": raw_order_id,
            "debt_id": raw_debt_id,
            "subject": raw_subject,
            "message": raw_message,
        }
        try:
            order_id_int = int(raw_order_id) if raw_order_id else None
            debt_id_int = int(raw_debt_id) if raw_debt_id else None
            if order_id_int is not None and not (1 <= order_id_int <= 9223372036854775807):
                raise ValueError("order_id out of bigint range")
            if debt_id_int is not None and not (1 <= debt_id_int <= 9223372036854775807):
                raise ValueError("debt_id out of bigint range")
        except ValueError:
            form_error = "Номер замовлення або заборгованості має бути коректним додатним числом."
        else:
            try:
                ticket = create_support_ticket(
                    request.user,
                    category=raw_category,
                    subject=raw_subject,
                    message=raw_message,
                    order_id=order_id_int,
                    debt_id=debt_id_int,
                )
            except DomainError as exc:
                form_error = exc.message
            else:
                messages.success(
                    request,
                    f"Звернення №{ticket.pk} створено. Адміністратор розгляне його найближчим часом.",
                )
                return redirect("core:support_list")

    tickets_qs = SupportTicket.objects.filter(author=request.user).select_related(
        "order", "debt", "handled_by"
    )
    paginator = Paginator(tickets_qs, 15)
    page_obj = paginator.get_page(request.GET.get("page"))

    return render(
        request,
        "core/support_list.html",
        {
            "role_categories": role_categories,
            "prefill": prefill,
            "form_error": form_error,
            "page_obj": page_obj,
            "tickets": page_obj.object_list,
        },
    )


def error_403(request: HttpRequest, exception=None) -> HttpResponse:
    if is_ajax_request(request):
        return json_error(
            "forbidden",
            "Доступ до цього ресурсу заборонено.",
            status=403,
        )
    return render(request, "errors/403.html", status=403)


def error_404(request: HttpRequest, exception=None) -> HttpResponse:
    if is_ajax_request(request):
        return json_error(
            "not_found",
            "Запитувану сторінку або ресурс не знайдено.",
            status=404,
        )
    return render(request, "errors/404.html", status=404)


def error_500(request: HttpRequest) -> HttpResponse:
    if is_ajax_request(request):
        return json_error(
            "server_error",
            "Внутрішня помилка сервера. Спробуйте пізніше.",
            status=500,
        )
    # Render standalone 500 template without RequestContext so an aborted DB
    # transaction or DB connection error in context processors cannot crash handler500.
    html = loader.get_template("errors/500.html").render()
    return HttpResponse(html, content_type="text/html; charset=utf-8", status=500)


@require_GET
def geo_reverse_view(request: HttpRequest) -> HttpResponse:
    """Resolve map coordinates into a Ukrainian address label via Nominatim."""
    raw_lat = (request.GET.get("lat") or "").strip()
    raw_lng = (request.GET.get("lng") or "").strip()
    if not raw_lat or not raw_lng:
        return json_error("validation_failed", "Потрібно передати координати lat та lng.", status=400)
    try:
        data = reverse_geocode(raw_lat, raw_lng)
    except ValidationFailed as exc:
        return json_error("validation_failed", exc.message, status=400)
    return json_ok(data)


@require_GET
def geo_search_view(request: HttpRequest) -> HttpResponse:
    """Search Ukrainian addresses for the Leaflet map address picker."""
    query = (request.GET.get("q") or "").strip()
    if len(query) < 3:
        return json_ok({"results": [], "fallback": False})
    data = search_address(query)
    return json_ok(data)
