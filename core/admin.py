"""Django Admin configuration for PlatformSettings and SupportTicket (C1, D2)."""

from __future__ import annotations

from decimal import Decimal

from django import forms
from django.contrib import admin, messages
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path, reverse
from django.utils.html import format_html, format_html_join
from django.utils.safestring import mark_safe

from core.exceptions import DomainError
from core.http import get_safe_redirect_url, safe_referer_redirect
from core.models import PlatformSettings, SupportTicket, TicketStatus
from core.services import resolve_support_ticket, take_support_ticket_in_progress

admin.site.site_header = "SmartDelivery — Панель адміністратора"
admin.site.site_title = "SmartDelivery Admin"
admin.site.index_title = "Керування платформою SmartDelivery"


class PlatformSettingsAdminForm(forms.ModelForm):
    """Admin form preserving existing values if newly added operational fields are omitted in partial POSTs."""

    class Meta:
        model = PlatformSettings
        fields = "__all__"

    _OPTIONAL_WITH_FALLBACK = (
        "default_min_order_amount",
        "courier_pickup_sla_min",
        "delivery_sla_min",
        "courier_requeue_grace_min",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for fname in self._OPTIONAL_WITH_FALLBACK:
            if fname in self.fields:
                self.fields[fname].required = False
        if "delivery_base_fee" in self.fields:
            self.fields["delivery_base_fee"].label = "Мінімальна (базова) вартість доставки (грн)"
            self.fields["delivery_base_fee"].help_text = (
                "Обов'язковий мінімум вартості доставки (> 0 грн), до якого додається доплата за відстань."
            )
        if "delivery_fee_per_km" in self.fields:
            self.fields["delivery_fee_per_km"].label = "Доплата за відстань (грн/км)"
            self.fields["delivery_fee_per_km"].help_text = (
                "Підсумкова формула доставки: Мінімальна вартість + (Доплата за км × Відстань у км)."
            )

    def clean(self):
        cleaned = super().clean()
        for fname in self._OPTIONAL_WITH_FALLBACK:
            if cleaned.get(fname) is None:
                cleaned[fname] = getattr(self.instance, fname)

        commission = cleaned.get("commission_percent")
        if commission is not None and not (Decimal("0.00") <= commission <= Decimal("100.00")):
            self.add_error("commission_percent", "Комісія платформи має бути в межах від 0.00 до 100.00%.")

        base_fee = cleaned.get("delivery_base_fee")
        if base_fee is not None and base_fee <= Decimal("0.00"):
            self.add_error(
                "delivery_base_fee",
                "Мінімальна вартість доставки має бути більшою за 0 грн.",
            )

        for money_field, label in (
            ("delivery_fee_per_km", "Доплата за 1 км"),
            ("default_min_order_amount", "Глобальна мінімальна сума замовлення"),
            ("courier_cash_limit", "Ліміт готівки на руках у кур'єра"),
        ):
            val = cleaned.get(money_field)
            if val is not None and val < Decimal("0.00"):
                self.add_error(money_field, f"{label} не може бути від'ємною.")

        max_dist = cleaned.get("max_delivery_distance_km")
        if max_dist is not None and max_dist <= Decimal("0.00"):
            self.add_error("max_delivery_distance_km", "Максимальна відстань доставки має бути більшою за 0.")

        for int_field, min_v, max_v, label in (
            ("partner_confirm_timeout_min", 1, 1440, "Таймаут підтвердження партнером"),
            ("courier_search_timeout_min", 1, 1440, "Таймаут пошуку кур'єра"),
            ("courier_pickup_sla_min", 1, 1440, "SLA забору замовлення"),
            ("delivery_sla_min", 1, 1440, "SLA доставки клієнту"),
            ("courier_requeue_grace_min", 0, 1440, "Пільговий інтервал після відмови кур'єра"),
        ):
            val = cleaned.get(int_field)
            if val is not None and not (min_v <= val <= max_v):
                self.add_error(int_field, f"{label} має бути в межах від {min_v} до {max_v} хв.")

        return cleaned


@admin.register(PlatformSettings)
class PlatformSettingsAdmin(admin.ModelAdmin):
    """Singleton admin for global tariffs, commission, timeouts, SLA, PIN, and cash limit."""

    form = PlatformSettingsAdminForm

    list_display = (
        "__str__",
        "commission_percent",
        "delivery_base_fee",
        "delivery_fee_per_km",
        "default_min_order_amount",
        "max_delivery_distance_km",
        "require_delivery_pin",
        "partner_confirm_timeout_min",
        "courier_search_timeout_min",
        "courier_cash_limit",
        "updated_at",
        "updated_by",
    )
    readonly_fields = ("id", "updated_at", "updated_by")
    fieldsets = (
        (
            "Тарифи, комісія та мінімальний чек (фіксуються при оформленні нових замовлень)",
            {
                "fields": (
                    "commission_percent",
                    "delivery_base_fee",
                    "delivery_fee_per_km",
                    "default_min_order_amount",
                    "max_delivery_distance_km",
                )
            },
        ),
        (
            "Операційні параметри, таймери, SLA та PIN (діють миттєво)",
            {
                "fields": (
                    "require_delivery_pin",
                    "partner_confirm_timeout_min",
                    "courier_search_timeout_min",
                    "courier_requeue_grace_min",
                    "courier_pickup_sla_min",
                    "delivery_sla_min",
                    "courier_cash_limit",
                )
            },
        ),
        (
            "Службова інформація",
            {"fields": ("id", "updated_at", "updated_by")},
        ),
    )

    def has_add_permission(self, request) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions

    def changelist_view(self, request, extra_context=None):
        PlatformSettings.load()
        return super().changelist_view(request, extra_context=extra_context)

    def save_model(self, request, obj, form, change) -> None:
        obj.updated_by = request.user
        super().save_model(request, obj, form, change)


@admin.register(SupportTicket)
class SupportTicketAdmin(admin.ModelAdmin):
    """Service-layer admin for resolving internal support tickets across all roles (C1, D2)."""

    list_display = (
        "id",
        "urgency_badge",
        "ticket_status",
        "category",
        "subject",
        "author",
        "author_role",
        "order_link",
        "created_at",
        "quick_actions_column",
    )
    list_filter = ("ticket_status", "category", "author_role", "created_at")
    search_fields = (
        "id",
        "subject",
        "message",
        "author__email",
        "author__full_name",
        "order__id",
    )
    readonly_fields = (
        "id",
        "author",
        "author_role",
        "category",
        "order_link",
        "debt_link",
        "subject",
        "message",
        "ticket_status",
        "admin_reply",
        "handled_by",
        "created_at",
        "updated_at",
        "resolved_at",
        "quick_actions_panel",
    )
    fieldsets = (
        (
            "Швидкі дії адміністратора",
            {"fields": ("quick_actions_panel",)},
        ),
        (
            "Суть звернення",
            {
                "fields": (
                    "id",
                    "ticket_status",
                    "category",
                    "author",
                    "author_role",
                    "order_link",
                    "debt_link",
                    "subject",
                    "message",
                )
            },
        ),
        (
            "Обробка та відповідь",
            {
                "fields": (
                    "admin_reply",
                    "handled_by",
                    "created_at",
                    "updated_at",
                    "resolved_at",
                )
            },
        ),
    )
    actions = ("action_take_in_progress", "action_resolve_ticket")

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
            "Використовуйте кнопки «Взяти в роботу» або «Відповісти та вирішити» для обробки звернення.",
            level=messages.WARNING,
        )

    def get_urls(self):
        custom = [
            path(
                "<int:ticket_id>/take/",
                self.admin_site.admin_view(self.quick_take_view),
                name="core_supportticket_quick_take",
            ),
            path(
                "<int:ticket_id>/resolve/",
                self.admin_site.admin_view(self.quick_resolve_view),
                name="core_supportticket_quick_resolve",
            ),
        ]
        return custom + super().get_urls()

    @admin.display(description="Пріоритет")
    def urgency_badge(self, obj: SupportTicket) -> str:
        if obj.is_urgent:
            return mark_safe(
                '<span style="color:#fff;background:#dc2626;padding:2px 6px;border-radius:4px;font-weight:600;">ТЕРМІНОВО</span>'
            )
        return "Звичайний"

    @admin.display(description="Замовлення")
    def order_link(self, obj: SupportTicket) -> str:
        if not obj.order_id:
            return "—"
        url = reverse("admin:orders_order_change", args=[obj.order_id])
        return format_html('<a href="{}">Замовлення #{}</a>', url, obj.order_id)

    @admin.display(description="Заборгованість")
    def debt_link(self, obj: SupportTicket) -> str:
        if not obj.debt_id:
            return "—"
        url = reverse("admin:finance_clientdebt_change", args=[obj.debt_id])
        return format_html('<a href="{}">Борг #{}</a>', url, obj.debt_id)

    @admin.display(description="Швидкі дії")
    def quick_actions_column(self, obj: SupportTicket) -> str:
        if obj.ticket_status == TicketStatus.RESOLVED:
            return "Вирішено"
        resolve_url = reverse("admin:core_supportticket_quick_resolve", args=[obj.pk])
        if obj.ticket_status == TicketStatus.OPEN:
            take_url = reverse("admin:core_supportticket_quick_take", args=[obj.pk])
            return format_html(
                '<a class="button" href="{}" data-admin-post="1" style="margin-right:4px;">В роботу</a>'
                '<a class="button" href="{}" style="background:#198754;color:#fff;">Відповісти</a>',
                take_url,
                resolve_url,
            )
        return format_html(
            '<a class="button" href="{}" style="background:#198754;color:#fff;">Відповісти</a>',
            resolve_url,
        )

    @admin.display(description="Дії зі зверненням")
    def quick_actions_panel(self, obj: SupportTicket) -> str:
        if not obj or not obj.pk:
            return "—"
        if obj.ticket_status == TicketStatus.RESOLVED:
            return mark_safe('<span style="color:#198754;font-weight:600;">Звернення вже вирішено.</span>')
        parts = []
        if obj.ticket_status == TicketStatus.OPEN:
            take_url = reverse("admin:core_supportticket_quick_take", args=[obj.pk])
            parts.append(
                format_html(
                    '<a class="button" href="{}" data-admin-post="1" style="margin-right:8px;">Взяти в роботу</a>',
                    take_url,
                )
            )
        resolve_url = reverse("admin:core_supportticket_quick_resolve", args=[obj.pk])
        parts.append(
            format_html(
                '<a class="button" href="{}" style="background:#198754;color:#fff;margin-right:8px;">Відповісти та вирішити</a>',
                resolve_url,
            )
        )
        if obj.order_id:
            ord_url = reverse("admin:orders_order_change", args=[obj.order_id])
            parts.append(
                format_html('<a class="button" href="{}">Відкрити замовлення #{}</a>', ord_url, obj.order_id)
            )
        return format_html_join("", "{}", ((p,) for p in parts))

    def quick_take_view(self, request, ticket_id: int):
        ticket = get_object_or_404(SupportTicket, pk=ticket_id)
        fallback = reverse("admin:core_supportticket_change", args=[ticket_id])
        if request.method != "POST":
            return render(
                request,
                "admin/actions/confirm_quick_action.html",
                {
                    **self.admin_site.each_context(request),
                    "title": f"Взяти звернення #{ticket.pk} в роботу",
                    "description": f"Перевести звернення #{ticket.pk} («{ticket.subject}») у статус «В роботі»?",
                    "confirm_label": "Взяти в роботу",
                    "next_url": get_safe_redirect_url(request, fallback),
                    "opts": self.model._meta,
                },
            )
        try:
            take_support_ticket_in_progress(ticket_id, request.user)
        except DomainError as exc:
            self.message_user(request, exc.message, level=messages.ERROR)
        else:
            self.message_user(request, f"Звернення #{ticket_id} взято в роботу.", level=messages.SUCCESS)
        return safe_referer_redirect(request, fallback)

    def quick_resolve_view(self, request, ticket_id: int):
        ticket = get_object_or_404(
            SupportTicket.objects.select_related("author", "order", "debt"),
            pk=ticket_id,
        )
        error_message = ""
        reply_value = ""
        if request.method == "POST":
            reply_value = (request.POST.get("admin_reply") or "").strip()
            try:
                resolve_support_ticket(ticket.pk, request.user, admin_reply=reply_value)
            except DomainError as exc:
                error_message = exc.message
            else:
                self.message_user(
                    request,
                    f"Звернення #{ticket.pk} вирішено та відповідь збережено.",
                    level=messages.SUCCESS,
                )
                return redirect(reverse("admin:core_supportticket_changelist"))
        return render(
            request,
            "admin/core/resolve_ticket.html",
            {
                **self.admin_site.each_context(request),
                "title": f"Відповідь на звернення #{ticket.pk}",
                "ticket": ticket,
                "reply_value": reply_value,
                "error_message": error_message,
                "opts": self.model._meta,
            },
        )

    @admin.action(description="Взяти обрані звернення в роботу")
    def action_take_in_progress(self, request, queryset):
        updated = 0
        for ticket in queryset:
            try:
                take_support_ticket_in_progress(ticket.pk, request.user)
                updated += 1
            except DomainError as exc:
                self.message_user(request, f"Тікет #{ticket.pk}: {exc.message}", level=messages.ERROR)
        if updated:
            self.message_user(request, f"Взято в роботу звернень: {updated}.", level=messages.SUCCESS)

    @admin.action(description="Відповісти та вирішити звернення")
    def action_resolve_ticket(self, request, queryset):
        tickets = list(queryset)
        if len(tickets) != 1:
            self.message_user(request, "Оберіть рівно одне звернення для відповіді.", level=messages.ERROR)
            return None
        return redirect(reverse("admin:core_supportticket_quick_resolve", args=[tickets[0].pk]))
