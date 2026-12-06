"""Readonly Django Admin for finance models, service actions, and platform summary page.

- `OrderSettlementAdmin`: strictly readonly (no add/change/delete).
- `LedgerEntryAdmin`: strictly readonly (no add/change/delete) + custom action
  «Сторнувати проводку» delegating to `finance.services.reverse_entry`.
- `ClientDebtAdmin`: readonly (no add/change/delete) + custom actions
  «Погасити вручну» (`close_debt_by_admin`) and «Списати борг» (`write_off_debt`).
- Custom admin page `/admin/finance/summary/` displaying all 7 platform metrics from
  `03_FSM_AND_FINANCE.md` §7.3 via `finance.selectors.get_platform_summary`.
"""

from __future__ import annotations

from datetime import date, timedelta

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path, reverse
from django.utils.html import format_html

from accounts.models import UserRole
from core.exceptions import DomainError
from core.http import get_safe_redirect_url, safe_referer_redirect
from core.timeutils import kyiv_now
from finance.models import (
    ClientDebt,
    FinanceRequest,
    FinanceRequestStatus,
    LedgerEntry,
    OrderSettlement,
)
from finance.selectors import get_platform_summary
from finance.services import (
    approve_finance_request,
    close_debt_by_admin,
    reject_finance_request,
    reverse_entry,
    write_off_debt,
)
from orders.constants import OrderStatus


def _parse_iso_date(raw: str | None) -> tuple[date | None, str | None]:
    cleaned = (raw or "").strip()
    if not cleaned:
        return None, None
    try:
        return date.fromisoformat(cleaned), None
    except ValueError:
        return None, f"Некоректний формат дати «{cleaned}». Використовуйте РРРР-ММ-ДД."


def platform_summary_admin_view(request):
    """Protected admin analytics page `/admin/finance/summary/` (TZ §4.1.5.3, 03_FSM §7.3)."""
    if not request.user.is_active or not request.user.is_staff or request.user.role != UserRole.ADMIN:
        raise PermissionDenied("Сторінка зведених показників доступна лише адміністратору.")

    date_from_raw = (request.GET.get("date_from") or "").strip()
    date_to_raw = (request.GET.get("date_to") or "").strip()
    date_from, err_from = _parse_iso_date(date_from_raw)
    date_to, err_to = _parse_iso_date(date_to_raw)

    period_error = err_from or err_to or ""
    date_to_exclusive: date | None = None
    if not period_error and date_to is not None:
        date_to_exclusive = date_to + timedelta(days=1)
    if not period_error and date_from is not None and date_to is not None and date_from > date_to:
        period_error = "Дата початку періоду не може бути пізнішою за дату завершення."
        date_from, date_to, date_to_exclusive = None, None, None

    summary = get_platform_summary(date_from=date_from, date_to=date_to_exclusive)

    status_rows = [
        {
            "code": status_choice.value,
            "label": status_choice.label,
            "count": summary["orders_by_status"].get(status_choice.value, 0),
        }
        for status_choice in OrderStatus
    ]

    today = kyiv_now().date()
    presets = {
        "today_from": today.isoformat(),
        "today_to": today.isoformat(),
        "week_from": (today - timedelta(days=6)).isoformat(),
        "week_to": today.isoformat(),
        "month_from": (today - timedelta(days=29)).isoformat(),
        "month_to": today.isoformat(),
    }

    context = {
        **admin.site.each_context(request),
        "title": "Зведені фінансові показники платформи",
        "summary": summary,
        "status_rows": status_rows,
        "date_from_raw": date_from_raw,
        "date_to_raw": date_to_raw,
        "date_from": date_from,
        "date_to": date_to,
        "period_error": period_error,
        "presets": presets,
    }
    return render(request, "admin/finance/summary.html", context)


def _install_finance_summary_admin_url() -> None:
    """Register `/admin/finance/summary/` on `admin.site` once (idempotent on re-import)."""
    if getattr(admin.site, "_sd_finance_summary_installed", False):
        return
    original_get_urls = admin.site.get_urls

    def get_urls_with_finance_summary():
        custom_urls = [
            path(
                "finance/summary/",
                admin.site.admin_view(platform_summary_admin_view),
                name="finance_platform_summary",
            ),
        ]
        return custom_urls + original_get_urls()

    admin.site.get_urls = get_urls_with_finance_summary  # type: ignore[method-assign]
    admin.site._sd_finance_summary_installed = True  # type: ignore[attr-defined]


_install_finance_summary_admin_url()


@admin.register(OrderSettlement)
class OrderSettlementAdmin(admin.ModelAdmin):
    """Strictly immutable, fully readonly admin for OrderSettlement."""

    list_display = (
        "id",
        "created_at",
        "order",
        "outcome",
        "payment_method",
        "items_total",
        "delivery_fee",
        "commission_percent",
        "commission_amount",
        "partner_amount",
        "courier_amount",
        "cash_collected",
    )
    list_filter = ("outcome", "payment_method", "created_at")
    date_hierarchy = "created_at"
    search_fields = ("order__id", "order__venue__name", "order__courier__user__email")
    readonly_fields = (
        "id",
        "order",
        "outcome",
        "payment_method",
        "items_total",
        "delivery_fee",
        "commission_percent",
        "commission_amount",
        "partner_amount",
        "courier_amount",
        "cash_collected",
        "created_at",
    )
    actions = None

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related("order", "order__venue", "order__courier", "order__courier__user")
        )

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False


@admin.register(LedgerEntry)
class LedgerEntryAdmin(admin.ModelAdmin):
    """Strictly immutable LedgerEntry admin with service-layer mirror reversal action."""

    list_display = (
        "id",
        "created_at",
        "entry_type",
        "account_display",
        "amount",
        "order",
        "reversal_of",
        "created_by",
        "memo",
    )
    list_filter = ("entry_type", "venue", "courier", "created_at")
    date_hierarchy = "created_at"
    search_fields = (
        "id",
        "operation_id",
        "memo",
        "venue__name",
        "courier__user__email",
        "courier__user__full_name",
        "order__id",
    )
    readonly_fields = (
        "id",
        "operation_id",
        "entry_type",
        "venue",
        "courier",
        "amount",
        "order",
        "reversal_of",
        "created_by",
        "memo",
        "created_at",
    )
    actions = ("action_reverse_entry",)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related("venue", "courier", "courier__user", "order", "reversal_of", "created_by")
        )

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions

    @admin.display(description="Рахунок (заклад / кур'єр)")
    def account_display(self, obj: LedgerEntry) -> str:
        if obj.venue_id is not None:
            return f"Заклад: {obj.venue.name}"
        if obj.courier_id is not None:
            return f"Кур'єр: {obj.courier.user.full_name} ({obj.courier.user.email})"
        return "—"

    @admin.action(description="Сторнувати проводку")
    def action_reverse_entry(self, request, queryset):
        entries = list(
            queryset.select_related("venue", "courier", "courier__user", "order", "reversal_of")
        )
        if len(entries) != 1:
            self.message_user(
                request,
                "Для сторнування оберіть рівно одну фінансову проводку.",
                level=messages.ERROR,
            )
            return None

        entry = entries[0]
        error_message = ""
        reason_value = ""

        if "apply" in request.POST:
            reason_value = (request.POST.get("reason") or "").strip()
            if not reason_value:
                error_message = "Для сторнування проводки необхідно вказати причину."
            else:
                try:
                    reversal = reverse_entry(entry.pk, admin=request.user, reason=reason_value)
                except DomainError as exc:
                    error_message = exc.message
                else:
                    self.message_user(
                        request,
                        f"Проводку #{entry.pk} успішно сторновано. "
                        f"Створено сторнувальну проводку #{reversal.pk} ({reversal.amount:+.2f} грн).",
                        level=messages.SUCCESS,
                    )
                    return None

        context = {
            **self.admin_site.each_context(request),
            "title": f"Сторнувати проводку #{entry.pk}",
            "opts": self.model._meta,
            "action_name": "action_reverse_entry",
            "selected_ids": [str(entry.pk)],
            "entry": entry,
            "reason_value": reason_value,
            "error_message": error_message,
        }
        return render(request, "admin/actions/ledger_reverse.html", context)


@admin.register(ClientDebt)
class ClientDebtAdmin(admin.ModelAdmin):
    """Readonly ClientDebt admin with service-layer manual close and write-off actions."""

    list_display = (
        "id",
        "client",
        "order",
        "amount",
        "status",
        "close_method",
        "created_at",
        "closed_at",
        "closed_by",
    )
    list_filter = ("status", "close_method", "created_at", "closed_at")
    date_hierarchy = "created_at"
    search_fields = (
        "id",
        "client__email",
        "client__full_name",
        "order__id",
        "close_reason",
    )
    readonly_fields = (
        "id",
        "client",
        "order",
        "amount",
        "status",
        "created_at",
        "closed_at",
        "closed_by",
        "close_method",
        "close_reason",
    )
    actions = ("action_close_debt_manually", "action_write_off_debt")

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related("client", "order", "order__venue", "closed_by")
        )

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions

    @admin.action(description="Погасити вручну")
    def action_close_debt_manually(self, request, queryset):
        debts = list(queryset.select_related("client", "order", "order__venue"))
        if not debts:
            self.message_user(
                request,
                "Оберіть хоча б одну заборгованість для погашення.",
                level=messages.ERROR,
            )
            return None

        error_message = ""
        note_value = ""

        if "apply" in request.POST:
            note_value = (request.POST.get("note") or "").strip()
            closed_count = 0
            for debt in debts:
                try:
                    close_debt_by_admin(debt.pk, admin=request.user, note=note_value)
                    closed_count += 1
                except DomainError as exc:
                    self.message_user(
                        request,
                        f"Борг #{debt.pk}: {exc.message}",
                        level=messages.ERROR,
                    )
            if closed_count:
                self.message_user(
                    request,
                    f"Вручну погашено заборгованостей: {closed_count}.",
                    level=messages.SUCCESS,
                )
            return None

        context = {
            **self.admin_site.each_context(request),
            "title": "Погасити заборгованість вручну",
            "opts": self.model._meta,
            "action_name": "action_close_debt_manually",
            "selected_ids": [str(debt.pk) for debt in debts],
            "debts": debts,
            "note_value": note_value,
            "error_message": error_message,
        }
        return render(request, "admin/actions/debt_close_manual.html", context)

    @admin.action(description="Списати борг")
    def action_write_off_debt(self, request, queryset):
        debts = list(queryset.select_related("client", "order", "order__venue"))
        if not debts:
            self.message_user(
                request,
                "Оберіть хоча б одну заборгованість для списання.",
                level=messages.ERROR,
            )
            return None

        error_message = ""
        reason_value = ""

        if "apply" in request.POST:
            reason_value = (request.POST.get("reason") or "").strip()
            if not reason_value:
                error_message = "Для списання заборгованості необхідно вказати причину."
            else:
                written_off_count = 0
                for debt in debts:
                    try:
                        write_off_debt(debt.pk, admin=request.user, reason=reason_value)
                        written_off_count += 1
                    except DomainError as exc:
                        self.message_user(
                            request,
                            f"Борг #{debt.pk}: {exc.message}",
                            level=messages.ERROR,
                        )
                if written_off_count:
                    self.message_user(
                        request,
                        f"Списано заборгованостей: {written_off_count}.",
                        level=messages.SUCCESS,
                    )
                return None

        context = {
            **self.admin_site.each_context(request),
            "title": "Списати заборгованість клієнта",
            "opts": self.model._meta,
            "action_name": "action_write_off_debt",
            "selected_ids": [str(debt.pk) for debt in debts],
            "debts": debts,
            "reason_value": reason_value,
            "error_message": error_message,
        }
        return render(request, "admin/actions/debt_write_off.html", context)



@admin.register(FinanceRequest)
class FinanceRequestAdmin(admin.ModelAdmin):
    """Service-layer admin for approving/rejecting participant finance requests (C7, D2)."""

    list_display = (
        "id",
        "request_status",
        "request_type",
        "requester",
        "amount",
        "payment_details",
        "ledger_entry",
        "created_at",
        "quick_actions_column",
    )
    list_filter = ("request_status", "request_type", "created_at")
    search_fields = (
        "id",
        "requester__email",
        "requester__full_name",
        "venue__name",
        "payment_details",
    )
    readonly_fields = (
        "quick_actions_panel",
        "id",
        "requester",
        "venue",
        "courier",
        "request_type",
        "amount",
        "payment_details",
        "request_status",
        "ledger_entry",
        "admin_note",
        "processed_by",
        "created_at",
        "processed_at",
    )
    fieldsets = (
        ("Швидкі дії адміністратора", {"fields": ("quick_actions_panel",)}),
        (
            "Деталі фінансової заявки",
            {
                "fields": (
                    "id",
                    "request_status",
                    "request_type",
                    "requester",
                    "venue",
                    "courier",
                    "amount",
                    "payment_details",
                )
            },
        ),
        (
            "Результат обробки",
            {"fields": ("ledger_entry", "admin_note", "processed_by", "created_at", "processed_at")},
        ),
    )
    actions = ("action_approve_requests", "action_reject_request")

    def has_add_permission(self, request) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions

    def save_model(self, request, obj, form, change) -> None:
        self.message_user(
            request,
            "Використовуйте кнопки «Схвалити та провести» або «Відхилити» для обробки заявки.",
            level=messages.WARNING,
        )

    def get_urls(self):
        custom = [
            path(
                "<int:req_id>/quick-approve/",
                self.admin_site.admin_view(self.quick_approve_view),
                name="finance_financerequest_quick_approve",
            ),
            path(
                "<int:req_id>/quick-reject/",
                self.admin_site.admin_view(self.quick_reject_view),
                name="finance_financerequest_quick_reject",
            ),
        ]
        return custom + super().get_urls()

    @admin.display(description="Швидкі дії")
    def quick_actions_column(self, obj: FinanceRequest) -> str:
        if obj.request_status != FinanceRequestStatus.PENDING:
            return obj.get_request_status_display()
        app_url = reverse("admin:finance_financerequest_quick_approve", args=[obj.pk])
        rej_url = reverse("admin:finance_financerequest_quick_reject", args=[obj.pk])
        return format_html(
            '<a class="button" href="{}" data-admin-post="1" style="background:#198754;color:#fff;margin-right:4px;">✓ Схвалити та провести</a>'
            '<a class="button" href="{}" style="background:#dc3545;color:#fff;">✗ Відхилити</a>',
            app_url,
            rej_url,
        )

    @admin.display(description="Керування заявкою")
    def quick_actions_panel(self, obj: FinanceRequest) -> str:
        if not obj or not obj.pk:
            return "—"
        return self.quick_actions_column(obj)

    def quick_approve_view(self, request, req_id: int):
        req_obj = get_object_or_404(
            FinanceRequest.objects.select_related("requester", "venue"), pk=req_id
        )
        fallback = reverse("admin:finance_financerequest_changelist")
        if request.method != "POST":
            return render(
                request,
                "admin/actions/confirm_quick_action.html",
                {
                    **self.admin_site.each_context(request),
                    "title": f"Підтвердження схвалення заявки #{req_obj.pk}",
                    "description": (
                        f"Схвалити заявку #{req_obj.pk} ({req_obj.get_request_type_display()}) "
                        f"на суму {req_obj.amount:.2f} грн від {req_obj.requester.email} "
                        "та створити фінансову проводку в журналі?"
                    ),
                    "confirm_label": "Схвалити та провести",
                    "next_url": get_safe_redirect_url(request, fallback),
                    "opts": self.model._meta,
                },
            )
        try:
            approved = approve_finance_request(req_id, request.user)
        except DomainError as exc:
            self.message_user(request, exc.message, level=messages.ERROR)
        else:
            self.message_user(
                request,
                f"Заявку #{approved.pk} виконано! Створено проводку #{approved.ledger_entry_id}.",
                level=messages.SUCCESS,
            )
        return safe_referer_redirect(request, fallback)

    def quick_reject_view(self, request, req_id: int):
        req_obj = get_object_or_404(FinanceRequest.objects.select_related("requester", "venue"), pk=req_id)
        error_message = ""
        note_value = ""
        if request.method == "POST":
            note_value = (request.POST.get("admin_note") or "").strip()
            try:
                reject_finance_request(req_obj.pk, request.user, admin_note=note_value)
            except DomainError as exc:
                error_message = exc.message
            else:
                self.message_user(
                    request,
                    f"Заявку #{req_obj.pk} відхилено.",
                    level=messages.WARNING,
                )
                return redirect(reverse("admin:finance_financerequest_changelist"))
        return render(
            request,
            "admin/finance/reject_request.html",
            {
                **self.admin_site.each_context(request),
                "title": f"Відхилення фінансової заявки #{req_obj.pk}",
                "req_obj": req_obj,
                "note_value": note_value,
                "error_message": error_message,
                "opts": self.model._meta,
            },
        )

    @admin.action(description="Схвалити та провести в журналі")
    def action_approve_requests(self, request, queryset):
        approved_count = 0
        for req in queryset:
            try:
                approve_finance_request(req.pk, request.user)
                approved_count += 1
            except DomainError as exc:
                self.message_user(request, f"Заявка #{req.pk}: {exc.message}", level=messages.ERROR)
        if approved_count:
            self.message_user(
                request,
                f"Схвалено та проведено заявок: {approved_count}.",
                level=messages.SUCCESS,
            )

    @admin.action(description="Відхилити обрану заявку")
    def action_reject_request(self, request, queryset):
        reqs = list(queryset)
        if len(reqs) != 1:
            self.message_user(request, "Оберіть рівно одну заявку для відхилення.", level=messages.ERROR)
            return None
        return redirect(reverse("admin:finance_financerequest_quick_reject", args=[reqs[0].pk]))
