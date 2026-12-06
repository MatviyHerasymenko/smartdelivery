"""Readonly Django Admin for Order and OrderStatusTransition with service-layer actions.

All status, snapshot, financial, and timestamp fields on `Order` are strictly readonly.
Direct POSTs to the Order change page never modify `Order.status` or any DB columns.
Administrative state transitions are executed exclusively via custom actions calling
`orders.services.admin_cancel_order` and `orders.services.admin_remove_courier`.
"""

from __future__ import annotations

from datetime import timedelta

from django.contrib import admin, messages
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path, reverse
from django.utils.html import format_html, format_html_join
from django.utils.safestring import mark_safe

from core.exceptions import DomainError
from core.http import get_safe_redirect_url, safe_referer_redirect
from core.models import PlatformSettings
from orders.constants import FINAL_STATUSES, OrderStatus
from orders.models import (
    CourierReview,
    Order,
    OrderFeedback,
    OrderItem,
    OrderStatusTransition,
    VenueReview,
)
from orders.review_services import set_review_visibility
from orders.services import (
    admin_cancel_order,
    admin_confirm_delivery_override,
    admin_remove_courier,
    admin_reset_delivery_pin_attempts,
    get_order_sla_info,
    get_sla_overdue_orders_q,
)


class OrderSlaFilter(admin.SimpleListFilter):
    """Filter stuck / SLA-overdue active orders in OrderAdmin (B7, C5, G6)."""

    title = "Контроль SLA / зависань"
    parameter_name = "sla_state"

    def lookups(self, request, model_admin):
        return (
            ("overdue", "Завислі (порушено SLA)"),
            ("active", "Усі активні (нефінальні)"),
        )

    def queryset(self, request, queryset):
        if self.value() == "active":
            return queryset.exclude(status__in=FINAL_STATUSES)
        if self.value() == "overdue":
            settings_obj = PlatformSettings.load()
            return queryset.filter(get_sla_overdue_orders_q(settings_obj))
        return queryset


class OrderItemReadonlyInline(admin.TabularInline):
    """Readonly snapshot lines of an order."""

    model = OrderItem
    extra = 0
    can_delete = False
    fields = ("item_name", "base_price", "modifiers_price", "unit_price", "quantity", "line_total")
    readonly_fields = fields

    def has_add_permission(self, request, obj=None) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False


class OrderStatusTransitionReadonlyInline(admin.TabularInline):
    """Readonly FSM transition audit log inline."""

    model = OrderStatusTransition
    extra = 0
    can_delete = False
    ordering = ("created_at", "id")
    fields = (
        "created_at",
        "code",
        "from_status",
        "to_status",
        "actor_role",
        "actor",
        "courier",
        "reason_code",
        "reason_text",
    )
    readonly_fields = fields

    def has_add_permission(self, request, obj=None) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False


ORDER_READONLY_FIELDS = (
    "quick_actions_panel",
    "id",
    "pickup_code",
    "checkout_token",
    "client",
    "venue",
    "courier",
    "status",
    "payment_method",
    "payment_status",
    "delivery_pin",
    "delivery_pin_attempts",
    "estimated_prep_minutes",
    "delivery_address_text",
    "delivery_entrance",
    "delivery_floor",
    "delivery_apartment",
    "delivery_intercom",
    "delivery_lat",
    "delivery_lng",
    "contact_phone",
    "customer_comment",
    "courier_comment",
    "cash_change_from",
    "distance_km",
    "items_total",
    "delivery_base_fee",
    "delivery_fee_per_km",
    "delivery_fee",
    "total",
    "commission_percent",
    "created_at",
    "confirmed_at",
    "ready_at",
    "courier_assigned_at",
    "last_courier_released_at",
    "picked_up_at",
    "closed_at",
    "closed_by_role",
    "closed_by",
    "outcome_reason_code",
    "outcome_reason_text",
    "updated_at",
)


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    """Safe Order admin: readonly snapshot/status fields + service-layer actions & card buttons."""

    list_display = (
        "id",
        "status",
        "sla_badge",
        "payment_method",
        "payment_status",
        "venue",
        "client",
        "courier",
        "delivery_pin",
        "total",
        "created_at",
    )
    list_filter = (
        OrderSlaFilter,
        "status",
        "payment_method",
        "payment_status",
        "venue",
        "courier",
        "created_at",
    )
    date_hierarchy = "created_at"
    search_fields = (
        "id",
        "client__email",
        "client__full_name",
        "venue__name",
        "courier__user__email",
        "courier__user__full_name",
        "contact_phone",
    )
    readonly_fields = ORDER_READONLY_FIELDS
    fieldsets = (
        (
            "Швидкі дії адміністратора",
            {"fields": ("quick_actions_panel",)},
        ),
        (
            "Основна інформація та статус (зміна лише через дії)",
            {
                "fields": (
                    "id",
                    "pickup_code",
                    "checkout_token",
                    "status",
                    "payment_method",
                    "payment_status",
                    "delivery_pin",
                    "delivery_pin_attempts",
                    "estimated_prep_minutes",
                    "client",
                    "venue",
                    "courier",
                )
            },
        ),
        (
            "Доставка та контакти (знімок)",
            {
                "fields": (
                    "delivery_address_text",
                    "delivery_entrance",
                    "delivery_floor",
                    "delivery_apartment",
                    "delivery_intercom",
                    "delivery_lat",
                    "delivery_lng",
                    "distance_km",
                    "contact_phone",
                    "cash_change_from",
                    "customer_comment",
                    "courier_comment",
                )
            },
        ),
        (
            "Фінансовий знімок на момент оформлення",
            {
                "fields": (
                    "items_total",
                    "delivery_base_fee",
                    "delivery_fee_per_km",
                    "delivery_fee",
                    "total",
                    "commission_percent",
                )
            },
        ),
        (
            "Хронологія та підсумок",
            {
                "fields": (
                    "created_at",
                    "confirmed_at",
                    "ready_at",
                    "courier_assigned_at",
                    "last_courier_released_at",
                    "picked_up_at",
                    "closed_at",
                    "closed_by_role",
                    "closed_by",
                    "outcome_reason_code",
                    "outcome_reason_text",
                    "updated_at",
                )
            },
        ),
    )
    inlines = (OrderItemReadonlyInline, OrderStatusTransitionReadonlyInline)
    actions = (
        "action_admin_cancel_order",
        "action_admin_remove_courier",
        "action_reset_pin_attempts",
    )

    def get_urls(self):
        custom = [
            path(
                "<int:order_id>/reset-pin/",
                self.admin_site.admin_view(self.quick_reset_pin_view),
                name="orders_order_reset_pin",
            ),
            path(
                "<int:order_id>/deliver-override/",
                self.admin_site.admin_view(self.quick_deliver_override_view),
                name="orders_order_deliver_override",
            ),
            path(
                "<int:order_id>/quick-cancel/",
                self.admin_site.admin_view(self.quick_cancel_view),
                name="orders_order_quick_cancel",
            ),
            path(
                "<int:order_id>/quick-remove-courier/",
                self.admin_site.admin_view(self.quick_remove_courier_view),
                name="orders_order_quick_remove_courier",
            ),
        ]
        return custom + super().get_urls()

    @admin.display(description="SLA")
    def sla_badge(self, obj: Order) -> str:
        sla = get_order_sla_info(obj, PlatformSettings.load())
        if sla["is_sla_overdue"]:
            return format_html(
                '<span style="color:#fff;background:#dc2626;padding:2px 6px;border-radius:4px;font-weight:600;">+{} хв</span>',
                sla["sla_overdue_minutes"],
            )
        return "ОК"

    @admin.display(description="Операційні дії")
    def quick_actions_panel(self, obj: Order) -> str:
        if not obj or not obj.pk:
            return "—"
        if obj.status in FINAL_STATUSES:
            return mark_safe('<span style="color:#64748b;">Замовлення у фінальному статусі — дії недоступні.</span>')
        parts = []
        if obj.status == OrderStatus.COURIER_ASSIGNED:
            rm_url = reverse("admin:orders_order_quick_remove_courier", args=[obj.pk])
            parts.append(
                format_html('<a class="button" href="{}" style="margin-right:6px;">Зняти кур\'єра (T10)</a>', rm_url)
            )
        if obj.status == OrderStatus.IN_DELIVERY:
            rst_url = reverse("admin:orders_order_reset_pin", args=[obj.pk])
            ov_url = reverse("admin:orders_order_deliver_override", args=[obj.pk])
            parts.append(
                format_html(
                    '<a class="button" href="{}" data-admin-post="1" style="margin-right:6px;">Скинути спроби PIN</a>',
                    rst_url,
                )
            )
            parts.append(
                format_html(
                    '<a class="button" href="{}" style="background:#198754;color:#fff;margin-right:6px;">Підтвердити вручення без PIN</a>',
                    ov_url,
                )
            )
        cancel_url = reverse("admin:orders_order_quick_cancel", args=[obj.pk])
        parts.append(
            format_html(
                '<a class="button" href="{}" style="background:#dc3545;color:#fff;">Примусово скасувати замовлення</a>',
                cancel_url,
            )
        )
        return format_html_join("", "{}", ((p,) for p in parts))

    def quick_reset_pin_view(self, request, order_id: int):
        order = get_object_or_404(Order, pk=order_id)
        fallback = reverse("admin:orders_order_change", args=[order_id])
        if request.method != "POST":
            return render(
                request,
                "admin/actions/confirm_quick_action.html",
                {
                    **self.admin_site.each_context(request),
                    "title": f"Скидання спроб PIN для замовлення #{order.pk}",
                    "description": (
                        f"Скинути лічильник невдалих спроб введення PIN-коду "
                        f"(поточно: {order.delivery_pin_attempts}) для замовлення #{order.pk}?"
                    ),
                    "confirm_label": "Скинути спроби PIN",
                    "next_url": get_safe_redirect_url(request, fallback),
                    "opts": self.model._meta,
                },
            )
        try:
            admin_reset_delivery_pin_attempts(order_id, request.user)
        except DomainError as exc:
            self.message_user(request, exc.message, level=messages.ERROR)
        else:
            self.message_user(request, f"Скинуто лічильник спроб PIN для замовлення #{order_id}.", level=messages.SUCCESS)
        return safe_referer_redirect(request, fallback)

    def quick_deliver_override_view(self, request, order_id: int):
        order = get_object_or_404(Order.objects.select_related("client", "venue", "courier__user"), pk=order_id)
        error_message = ""
        reason_value = ""
        if request.method == "POST":
            reason_value = (request.POST.get("reason_text") or "").strip()
            cash_received = request.POST.get("cash_received") == "1"
            try:
                admin_confirm_delivery_override(
                    order.pk,
                    request.user,
                    reason_text=reason_value,
                    cash_received=cash_received,
                )
            except DomainError as exc:
                error_message = exc.message
            else:
                self.message_user(
                    request,
                    f"Доставку замовлення #{order.pk} підтверджено адміністратором без PIN.",
                    level=messages.SUCCESS,
                )
                return redirect(reverse("admin:orders_order_change", args=[order.pk]))
        return render(
            request,
            "admin/orders/confirm_delivery_override.html",
            {
                **self.admin_site.each_context(request),
                "title": f"Підтвердити вручення замовлення #{order.pk} без PIN",
                "order": order,
                "reason_value": reason_value,
                "error_message": error_message,
                "opts": self.model._meta,
            },
        )

    def quick_cancel_view(self, request, order_id: int):
        order = get_object_or_404(Order.objects.select_related("client", "venue", "courier__user"), pk=order_id)
        error_message = ""
        reason_value = ""
        if request.method == "POST":
            reason_value = (request.POST.get("reason_text") or "").strip()
            try:
                admin_cancel_order(order.pk, request.user, reason_text=reason_value)
            except DomainError as exc:
                error_message = exc.message
            else:
                self.message_user(request, f"Замовлення #{order.pk} примусово скасовано.", level=messages.SUCCESS)
                return redirect(reverse("admin:orders_order_change", args=[order.pk]))
        return render(
            request,
            "admin/actions/order_admin_cancel.html",
            {
                **self.admin_site.each_context(request),
                "title": f"Примусове скасування замовлення #{order.pk}",
                "opts": self.model._meta,
                "action_name": "",
                "selected_ids": [str(order.pk)],
                "orders": [order],
                "reason_value": reason_value,
                "error_message": error_message,
            },
        )

    def quick_remove_courier_view(self, request, order_id: int):
        order = get_object_or_404(Order.objects.select_related("client", "venue", "courier__user"), pk=order_id)
        error_message = ""
        reason_value = ""
        if request.method == "POST":
            reason_value = (request.POST.get("reason_text") or "").strip()
            try:
                admin_remove_courier(order.pk, request.user, reason_text=reason_value)
            except DomainError as exc:
                error_message = exc.message
            else:
                self.message_user(
                    request,
                    f"Кур'єра знято із замовлення #{order.pk}, замовлення повернуто в чергу.",
                    level=messages.SUCCESS,
                )
                return redirect(reverse("admin:orders_order_change", args=[order.pk]))
        return render(
            request,
            "admin/actions/order_remove_courier.html",
            {
                **self.admin_site.each_context(request),
                "title": f"Зняти кур'єра із замовлення #{order.pk}",
                "opts": self.model._meta,
                "action_name": "",
                "selected_ids": [str(order.pk)],
                "orders": [order],
                "reason_value": reason_value,
                "error_message": error_message,
            },
        )

    @admin.action(description="Скинути лічильник спроб PIN-коду")
    def action_reset_pin_attempts(self, request, queryset):
        updated = 0
        for order in queryset:
            try:
                admin_reset_delivery_pin_attempts(order.pk, request.user)
                updated += 1
            except DomainError as exc:
                self.message_user(request, f"Замовлення #{order.pk}: {exc.message}", level=messages.ERROR)
        if updated:
            self.message_user(request, f"Скинуто спроби PIN для {updated} замовлень.", level=messages.SUCCESS)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related("client", "venue", "courier", "courier__user", "closed_by")
        )

    def has_add_permission(self, request) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions

    def save_model(self, request, obj, form, change) -> None:
        # Defense in depth: direct edits to Order rows are forbidden; all fields are readonly.
        # Skipping obj.save() guarantees final orders cannot fail DB guard triggers on stray POSTs.
        self.message_user(
            request,
            "Пряме редагування замовлень заборонено. Використовуйте дії у списку замовлень.",
            level=messages.WARNING,
        )

    @admin.action(description="Примусово скасувати замовлення")
    def action_admin_cancel_order(self, request, queryset):
        orders = list(queryset.select_related("client", "venue", "courier", "courier__user"))
        if not orders:
            self.message_user(request, "Оберіть хоча б одне замовлення.", level=messages.ERROR)
            return None

        error_message = ""
        reason_value = ""

        if "apply" in request.POST:
            reason_value = (request.POST.get("reason_text") or "").strip()
            if not reason_value:
                error_message = "Для примусового скасування необхідно вказати причину."
            else:
                cancelled = 0
                for order in orders:
                    try:
                        admin_cancel_order(order.pk, request.user, reason_text=reason_value)
                        cancelled += 1
                    except DomainError as exc:
                        self.message_user(
                            request,
                            f"Замовлення №{order.pk}: {exc.message}",
                            level=messages.ERROR,
                        )
                if cancelled:
                    self.message_user(
                        request,
                        f"Примусово скасовано замовлень: {cancelled}.",
                        level=messages.SUCCESS,
                    )
                return None

        context = {
            **self.admin_site.each_context(request),
            "title": "Примусово скасувати замовлення",
            "opts": self.model._meta,
            "action_name": "action_admin_cancel_order",
            "selected_ids": [str(order.pk) for order in orders],
            "orders": orders,
            "reason_value": reason_value,
            "error_message": error_message,
        }
        return render(request, "admin/actions/order_admin_cancel.html", context)

    @admin.action(description="Зняти кур'єра до забору")
    def action_admin_remove_courier(self, request, queryset):
        orders = list(queryset.select_related("client", "venue", "courier", "courier__user"))
        if not orders:
            self.message_user(request, "Оберіть хоча б одне замовлення.", level=messages.ERROR)
            return None

        error_message = ""
        reason_value = ""

        if "apply" in request.POST:
            reason_value = (request.POST.get("reason_text") or "").strip()
            if not reason_value:
                error_message = "Для зняття кур'єра необхідно вказати причину."
            else:
                released = 0
                for order in orders:
                    try:
                        admin_remove_courier(order.pk, request.user, reason_text=reason_value)
                        released += 1
                    except DomainError as exc:
                        self.message_user(
                            request,
                            f"Замовлення №{order.pk}: {exc.message}",
                            level=messages.ERROR,
                        )
                if released:
                    self.message_user(
                        request,
                        f"Знято кур'єра та повернуто в чергу замовлень: {released}.",
                        level=messages.SUCCESS,
                    )
                return None

        context = {
            **self.admin_site.each_context(request),
            "title": "Зняти кур'єра до забору замовлення",
            "opts": self.model._meta,
            "action_name": "action_admin_remove_courier",
            "selected_ids": [str(order.pk) for order in orders],
            "orders": orders,
            "reason_value": reason_value,
            "error_message": error_message,
        }
        return render(request, "admin/actions/order_remove_courier.html", context)


@admin.register(OrderStatusTransition)
class OrderStatusTransitionAdmin(admin.ModelAdmin):
    """Strictly append-only, fully readonly audit log of FSM transitions."""

    list_display = (
        "id",
        "created_at",
        "order",
        "code",
        "from_status",
        "to_status",
        "actor_role",
        "actor",
        "courier",
        "reason_code",
    )
    list_filter = ("code", "from_status", "to_status", "actor_role", "created_at")
    date_hierarchy = "created_at"
    search_fields = (
        "order__id",
        "actor__email",
        "courier__user__email",
        "reason_text",
    )
    readonly_fields = (
        "id",
        "order",
        "code",
        "from_status",
        "to_status",
        "actor_role",
        "actor",
        "courier",
        "reason_code",
        "reason_text",
        "created_at",
    )
    actions = None

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related("order", "actor", "courier", "courier__user")
        )

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False


@admin.register(OrderFeedback)
class OrderFeedbackAdmin(admin.ModelAdmin):
    """Readonly admin view of post-delivery client quality confirmations (G3)."""

    list_display = ("id", "order", "client", "is_satisfied", "comment", "created_at")
    list_filter = ("is_satisfied", "created_at")
    search_fields = ("order__id", "client__email", "client__full_name", "comment")
    readonly_fields = ("id", "order", "client", "is_satisfied", "comment", "created_at")

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False


class BaseReviewAdmin(admin.ModelAdmin):
    """Readonly admin for client reviews with service-layer visibility moderation."""

    actions = ("action_hide_reviews", "action_show_reviews")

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
            "Пряме редагування відгуків заборонено. Використовуйте дії модерації у списку.",
            level=messages.WARNING,
        )

    @admin.action(description="Приховати вибрані відгуки з публічного показу")
    def action_hide_reviews(self, request, queryset):
        updated = 0
        for review in queryset:
            try:
                set_review_visibility(review, request.user, is_visible=False)
                updated += 1
            except DomainError as exc:
                self.message_user(request, exc.message, level=messages.ERROR)
        if updated:
            self.message_user(
                request,
                f"Приховано відгуків: {updated}.",
                level=messages.SUCCESS,
            )

    @admin.action(description="Повернути вибрані відгуки у публічний показ")
    def action_show_reviews(self, request, queryset):
        updated = 0
        for review in queryset:
            try:
                set_review_visibility(review, request.user, is_visible=True)
                updated += 1
            except DomainError as exc:
                self.message_user(request, exc.message, level=messages.ERROR)
        if updated:
            self.message_user(
                request,
                f"Повернуто в публічний показ відгуків: {updated}.",
                level=messages.SUCCESS,
            )


@admin.register(VenueReview)
class VenueReviewAdmin(BaseReviewAdmin):
    """Readonly admin moderation panel for venue reviews."""

    list_display = ("id", "venue", "order", "client", "rating", "is_visible", "created_at")
    list_filter = ("rating", "is_visible", "venue", "created_at")
    date_hierarchy = "created_at"
    search_fields = ("order__id", "venue__name", "client__email", "client__full_name", "comment")
    readonly_fields = (
        "id",
        "order",
        "venue",
        "client",
        "rating",
        "comment",
        "is_visible",
        "created_at",
        "updated_at",
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("order", "venue", "client")


@admin.register(CourierReview)
class CourierReviewAdmin(BaseReviewAdmin):
    """Readonly admin moderation panel for courier reviews."""

    list_display = ("id", "courier", "order", "client", "rating", "is_visible", "created_at")
    list_filter = ("rating", "is_visible", "courier", "created_at")
    date_hierarchy = "created_at"
    search_fields = (
        "order__id",
        "courier__user__email",
        "courier__user__full_name",
        "client__email",
        "client__full_name",
        "comment",
    )
    readonly_fields = (
        "id",
        "order",
        "courier",
        "client",
        "rating",
        "comment",
        "is_visible",
        "created_at",
        "updated_at",
    )

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related("order", "courier", "courier__user", "client")
        )
