"""Views for partner finance, courier finance, and client debt payment."""

from __future__ import annotations

from datetime import date, timedelta

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET, require_POST

from accounts.models import CourierProfile, CourierTransportType, UserRole
from catalog.models import Venue
from core.exceptions import DomainError
from core.http import is_ajax_request, json_domain_error, json_ok
from core.models import PlatformSettings
from core.permissions import role_required, verified_required
from core.timeutils import kyiv_now
from finance.models import FinanceRequest, FinanceRequestType
from finance.selectors import (
    get_courier_financial_summary,
    get_courier_ledger,
    get_venue_financial_summary,
    get_venue_ledger,
)
from finance.services import (
    cancel_finance_request,
    create_courier_finance_request,
    create_partner_payout_request,
    pay_debt_by_client,
)


def _parse_period_query(
    request: HttpRequest,
) -> tuple[date | None, date | None, str, str, str]:
    """Parse optional calendar period filters (`preset` or `date_from`/`date_to`) in Europe/Kyiv.

    Calendar end date entered by the user (`date_to`) is treated inclusively in the UI
    and converted into the half-open upper bound `date_to + 1 day` for selectors.
    """
    preset = (request.GET.get("preset") or "").strip().lower()
    raw_from = (request.GET.get("date_from") or "").strip()
    raw_to = (request.GET.get("date_to") or "").strip()
    today = kyiv_now().date()

    if preset == "today":
        return today, today + timedelta(days=1), today.isoformat(), today.isoformat(), "today"
    if preset == "7d":
        start = today - timedelta(days=6)
        return start, today + timedelta(days=1), start.isoformat(), today.isoformat(), "7d"
    if preset == "30d":
        start = today - timedelta(days=29)
        return start, today + timedelta(days=1), start.isoformat(), today.isoformat(), "30d"
    if preset == "all":
        return None, None, "", "", "all"

    parsed_from: date | None = None
    parsed_to_exclusive: date | None = None
    parsed_to_inclusive: date | None = None

    if raw_from:
        try:
            parsed_from = date.fromisoformat(raw_from)
        except ValueError:
            messages.warning(request, "Некоректний формат початкової дати. Показано дані без обмеження.")
            raw_from = ""

    if raw_to:
        try:
            parsed_to_inclusive = date.fromisoformat(raw_to)
            parsed_to_exclusive = parsed_to_inclusive + timedelta(days=1)
        except ValueError:
            messages.warning(request, "Некоректний формат кінцевої дати. Показано дані без обмеження.")
            raw_to = ""

    if (
        parsed_from is not None
        and parsed_to_inclusive is not None
        and parsed_from > parsed_to_inclusive
    ):
        messages.warning(
            request,
            "Початкова дата не може бути пізнішою за кінцеву. Фільтр періоду скинуто.",
        )
        return None, None, "", "", "all"

    active_preset = "custom" if (parsed_from or parsed_to_inclusive) else "all"
    return parsed_from, parsed_to_exclusive, raw_from, raw_to, active_preset


@role_required(UserRole.PARTNER)
@verified_required
@require_GET
def partner_finance_summary_view(request: HttpRequest) -> HttpResponse:
    """Partner financial dashboard and ledger history (`/partner/finance/`)."""
    venue = Venue.objects.select_related("category").filter(owner=request.user).first()
    if venue is None:
        messages.warning(
            request,
            "Для вашого облікового запису ще не налаштовано заклад. Зверніться до адміністратора.",
        )
        return redirect("catalog:partner_profile")

    date_from, date_to_excl, raw_from, raw_to, active_preset = _parse_period_query(request)
    summary = get_venue_financial_summary(
        venue,
        date_from=date_from,
        date_to=date_to_excl,
    )
    ledger_qs = get_venue_ledger(venue, date_from=date_from, date_to=date_to_excl)
    paginator = Paginator(ledger_qs, 25)
    page_obj = paginator.get_page(request.GET.get("page"))
    ledger_entries = list(page_obj.object_list)
    finance_requests = list(
        FinanceRequest.objects.filter(venue=venue).select_related("processed_by")[:20]
    )
    platform_settings = PlatformSettings.load()
    effective_commission = (
        venue.commission_percent_override
        if venue.commission_percent_override is not None
        else platform_settings.commission_percent
    )

    return render(
        request,
        "finance/partner_summary.html",
        {
            "venue": venue,
            "summary": summary,
            "ledger_entries": ledger_entries,
            "page_obj": page_obj,
            "finance_requests": finance_requests,
            "effective_commission": effective_commission,
            "is_custom_commission": venue.commission_percent_override is not None,
            "date_from": raw_from,
            "date_to": raw_to,
            "active_preset": active_preset,
        },
    )


@role_required(UserRole.PARTNER)
@verified_required
@require_POST
def partner_request_payout_view(request: HttpRequest) -> HttpResponse:
    """Partner initiates a payout request (C7)."""
    try:
        req = create_partner_payout_request(
            request.user,
            amount=(request.POST.get("amount") or "").strip(),
            payment_details=(request.POST.get("payment_details") or "").strip(),
        )
    except DomainError as exc:
        messages.error(request, exc.message)
    else:
        messages.success(
            request,
            f"Заявку #{req.pk} на виплату {req.amount:.2f} грн надіслано адміністратору.",
        )
    return redirect("finance:partner_summary")


@role_required(UserRole.COURIER)
@verified_required
@require_GET
def courier_finance_summary_view(request: HttpRequest) -> HttpResponse:
    """Courier balance, cash-on-hand limit, stats, and ledger history (`/courier/finance/`)."""
    profile, _ = CourierProfile.objects.select_related("user").get_or_create(
        user=request.user,
        defaults={"transport_type": CourierTransportType.FOOT},
    )

    date_from, date_to_excl, raw_from, raw_to, active_preset = _parse_period_query(request)
    summary = get_courier_financial_summary(
        profile,
        date_from=date_from,
        date_to=date_to_excl,
    )
    ledger_qs = get_courier_ledger(profile, date_from=date_from, date_to=date_to_excl)
    paginator = Paginator(ledger_qs, 25)
    page_obj = paginator.get_page(request.GET.get("page"))
    ledger_entries = list(page_obj.object_list)
    finance_requests = list(
        FinanceRequest.objects.filter(courier=profile).select_related("processed_by")[:20]
    )

    return render(
        request,
        "finance/courier_summary.html",
        {
            "profile": profile,
            "summary": summary,
            "ledger_entries": ledger_entries,
            "page_obj": page_obj,
            "finance_requests": finance_requests,
            "date_from": raw_from,
            "date_to": raw_to,
            "active_preset": active_preset,
        },
    )


@role_required(UserRole.COURIER)
@verified_required
@require_POST
def courier_request_finance_view(request: HttpRequest) -> HttpResponse:
    """Courier initiates a cash handover or balance payout request (C7)."""
    req_type = (request.POST.get("request_type") or FinanceRequestType.CASH_HANDOVER).strip()
    try:
        req = create_courier_finance_request(
            request.user,
            request_type=req_type,
            amount=(request.POST.get("amount") or "").strip(),
            payment_details=(request.POST.get("payment_details") or "").strip(),
        )
    except DomainError as exc:
        messages.error(request, exc.message)
    else:
        messages.success(
            request,
            f"Заявку #{req.pk} ({req.get_request_type_display()}: {req.amount:.2f} грн) надіслано адміністратору.",
        )
    return redirect("finance:courier_summary")


@role_required(UserRole.PARTNER, UserRole.COURIER)
@verified_required
@require_POST
def cancel_finance_request_view(request: HttpRequest, request_id: int) -> HttpResponse:
    """Cancel own pending finance request (partner or courier)."""
    try:
        cancel_finance_request(request_id, request.user)
    except DomainError as exc:
        if exc.http_status == 403:
            raise PermissionDenied(exc.message)
        messages.error(request, exc.message)
    else:
        messages.info(request, f"Заявку #{request_id} скасовано.")
    if request.user.role == UserRole.PARTNER:
        return redirect("finance:partner_summary")
    return redirect("finance:courier_summary")


@role_required(UserRole.CLIENT)
@require_POST
def client_pay_debt_view(request: HttpRequest, debt_id: int) -> HttpResponse:
    """Demonstrative client card payment of an open debt (`/profile/debts/<id>/pay/`)."""
    try:
        debt = pay_debt_by_client(debt_id, request.user)
    except DomainError as exc:
        if is_ajax_request(request):
            return json_domain_error(exc)
        if exc.http_status == 403:
            raise PermissionDenied(exc.message)
        messages.error(request, exc.message)
        return redirect("accounts:client_profile")

    success_msg = (
        f"Заборгованість за замовленням №{debt.order_id} на суму {debt.amount:.2f} грн "
        "успішно погашено (демо-оплата карткою). Оформлення нових замовлень розблоковано."
    )
    if is_ajax_request(request):
        return json_ok(
            {
                "debt_id": debt.pk,
                "order_id": debt.order_id,
                "status": debt.status,
                "status_display": debt.get_status_display(),
                "close_method": debt.close_method,
            },
            message=success_msg,
        )

    messages.success(request, success_msg)
    return redirect("accounts:client_profile")
