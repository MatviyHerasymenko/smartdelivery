"""Django Admin configuration for accounts with readonly verification and service actions."""

from __future__ import annotations

from decimal import Decimal

from django import forms
from django.contrib import admin, messages
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path, reverse
from django.utils.html import format_html, format_html_join

from accounts.forms import AdminUserChangeForm, AdminUserCreationForm
from accounts.models import ClientProfile, CourierProfile, User, UserRole
from accounts.services import set_user_active, verify_user
from core.exceptions import DomainError
from core.http import get_safe_redirect_url, safe_referer_redirect
from finance.selectors import get_courier_balance, get_courier_cash_on_hand
from finance.services import accept_cash_with_netting, record_courier_payout


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    """Administrator interface for platform users.

    Per specification (02_DB_SCHEMA.md §3.1 & AGENTS.md):
    - `is_verified` and `verified_at` are strictly readonly;
    - verification, activation, and deactivation are performed through custom
      actions delegating to `accounts.services`;
    - users are never deleted (deactivation is used instead).
    """

    form = AdminUserChangeForm
    add_form = AdminUserCreationForm

    ordering = ("-date_joined",)
    list_display = (
        "email",
        "full_name",
        "role",
        "phone",
        "is_verified",
        "is_active",
        "date_joined",
        "quick_actions_column",
    )
    list_filter = ("role", "is_verified", "is_active", "is_staff")
    search_fields = ("email", "full_name", "phone")
    readonly_fields = (
        "quick_actions_panel",
        "is_verified",
        "verified_at",
        "last_login",
        "date_joined",
    )

    def get_readonly_fields(self, request, obj=None):
        base = list(super().get_readonly_fields(request, obj))
        if obj is not None:
            for field in ("role", "is_active"):
                if field not in base:
                    base.append(field)
        return tuple(base)

    fieldsets = (
        ("Швидкі дії адміністратора", {"fields": ("quick_actions_panel",)}),
        ("Облікові дані", {"fields": ("email", "password")}),
        ("Персональні дані", {"fields": ("full_name", "phone", "avatar")}),
        (
            "Роль та статус (верифікація й активація — кнопками зверху)",
            {
                "fields": (
                    "role",
                    "is_verified",
                    "verified_at",
                    "is_active",
                    "is_staff",
                    "is_superuser",
                )
            },
        ),
        ("Права доступу", {"fields": ("groups", "user_permissions")}),
        ("Важливі дати", {"fields": ("last_login", "date_joined")}),
    )
    add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": (
                    "email",
                    "full_name",
                    "phone",
                    "role",
                    "password1",
                    "password2",
                    "is_staff",
                    "is_superuser",
                ),
            },
        ),
    )

    actions = (
        "action_verify_users",
        "action_activate_users",
        "action_deactivate_users",
    )

    def has_delete_permission(self, request, obj=None) -> bool:
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions

    def get_urls(self):
        custom = [
            path(
                "<int:user_id>/quick-verify/",
                self.admin_site.admin_view(self.quick_verify_view),
                name="accounts_user_quick_verify",
            ),
            path(
                "<int:user_id>/quick-toggle-active/",
                self.admin_site.admin_view(self.quick_toggle_active_view),
                name="accounts_user_quick_toggle_active",
            ),
        ]
        return custom + super().get_urls()

    def quick_verify_view(self, request, user_id: int):
        target = get_object_or_404(User, pk=user_id)
        fallback = reverse("admin:accounts_user_change", args=[user_id])
        if request.method != "POST":
            return render(
                request,
                "admin/actions/confirm_quick_action.html",
                {
                    **self.admin_site.each_context(request),
                    "title": f"Верифікація користувача {target.email}",
                    "description": f"Підтвердити верифікацію облікового запису {target.full_name} ({target.email})?",
                    "confirm_label": "Верифікувати",
                    "next_url": get_safe_redirect_url(request, fallback),
                    "opts": self.model._meta,
                },
            )
        try:
            verify_user(target, actor=request.user)
        except DomainError as exc:
            self.message_user(request, exc.message, level=messages.ERROR)
        else:
            self.message_user(
                request,
                f"Користувача {target.email} успішно верифіковано!",
                level=messages.SUCCESS,
            )
        return safe_referer_redirect(request, fallback)

    def quick_toggle_active_view(self, request, user_id: int):
        target = get_object_or_404(User, pk=user_id)
        new_active = not target.is_active
        fallback = reverse("admin:accounts_user_change", args=[user_id])
        if request.method != "POST":
            verb = "Активувати" if new_active else "Деактивувати"
            return render(
                request,
                "admin/actions/confirm_quick_action.html",
                {
                    **self.admin_site.each_context(request),
                    "title": f"{verb} користувача {target.email}",
                    "description": f"{verb} обліковий запис {target.full_name} ({target.email})?",
                    "confirm_label": verb,
                    "next_url": get_safe_redirect_url(request, fallback),
                    "opts": self.model._meta,
                },
            )
        try:
            set_user_active(target, is_active=new_active, actor=request.user)
        except DomainError as exc:
            self.message_user(request, exc.message, level=messages.ERROR)
        else:
            label = "активовано" if new_active else "деактивовано"
            self.message_user(
                request,
                f"Обліковий запис {target.email} {label}.",
                level=messages.SUCCESS,
            )
        return safe_referer_redirect(request, fallback)

    @admin.display(description="Швидкі дії")
    def quick_actions_column(self, obj: User) -> str:
        parts = []
        if not obj.is_verified:
            url = reverse("admin:accounts_user_quick_verify", args=[obj.pk])
            parts.append(
                format_html(
                    '<a class="button" href="{}" data-admin-post="1" style="background:#198754;color:#fff;margin-right:4px;">✓ Верифікувати</a>',
                    url,
                )
            )
        toggle_url = reverse("admin:accounts_user_quick_toggle_active", args=[obj.pk])
        if obj.is_active:
            parts.append(
                format_html(
                    '<a class="button" href="{}" data-admin-post="1" style="background:#dc3545;color:#fff;">Деактивувати</a>',
                    toggle_url,
                )
            )
        else:
            parts.append(
                format_html(
                    '<a class="button" href="{}" data-admin-post="1" style="background:#0d6efd;color:#fff;">Активувати</a>',
                    toggle_url,
                )
            )
        return format_html_join("", "{}", ((p,) for p in parts))

    @admin.display(description="Керування обліковим записом")
    def quick_actions_panel(self, obj: User) -> str:
        if not obj or not obj.pk:
            return "Збережіть користувача, щоб відкрити швидкі дії."
        return self.quick_actions_column(obj)

    @admin.action(description="Верифікувати обраних користувачів")
    def action_verify_users(self, request, queryset):
        verified_count = 0
        for user in queryset:
            try:
                was_verified = user.is_verified
                verify_user(user, actor=request.user)
                if not was_verified:
                    verified_count += 1
            except DomainError as exc:
                self.message_user(
                    request,
                    f"{user.email}: {exc.message}",
                    level=messages.ERROR,
                )
        if verified_count:
            self.message_user(
                request,
                f"Верифіковано користувачів: {verified_count}.",
                level=messages.SUCCESS,
            )
        else:
            self.message_user(
                request,
                "Обрані користувачі вже були верифіковані.",
                level=messages.INFO,
            )

    @admin.action(description="Активувати обраних користувачів")
    def action_activate_users(self, request, queryset):
        updated_count = 0
        for user in queryset:
            try:
                if not user.is_active:
                    set_user_active(user, is_active=True, actor=request.user)
                    updated_count += 1
            except DomainError as exc:
                self.message_user(
                    request,
                    f"{user.email}: {exc.message}",
                    level=messages.ERROR,
                )
        self.message_user(
            request,
            f"Активовано користувачів: {updated_count}.",
            level=messages.SUCCESS if updated_count else messages.INFO,
        )

    @admin.action(description="Деактивувати обраних користувачів")
    def action_deactivate_users(self, request, queryset):
        updated_count = 0
        for user in queryset:
            try:
                if user.is_active:
                    set_user_active(user, is_active=False, actor=request.user)
                    updated_count += 1
            except DomainError as exc:
                self.message_user(
                    request,
                    f"{user.email}: {exc.message}",
                    level=messages.ERROR,
                )
        if updated_count:
            self.message_user(
                request,
                f"Деактивовано користувачів: {updated_count}.",
                level=messages.SUCCESS,
            )


class ClientProfileAdminForm(forms.ModelForm):
    """Validate paired and bounded delivery coordinates matching PostgreSQL CHECK constraints."""

    class Meta:
        model = ClientProfile
        fields = "__all__"

    def clean(self):
        cleaned = super().clean()
        user = cleaned.get("user")
        if user is not None:
            if user.role != UserRole.CLIENT:
                self.add_error("user", "Профіль клієнта може належати лише користувачу з роллю «Клієнт».")
            if self.instance.pk and user.pk != self.instance.pk:
                self.add_error("user", "Неможливо переприв'язати існуючий профіль іншому користувачу.")
        lat = cleaned.get("delivery_lat")
        lng = cleaned.get("delivery_lng")
        if (lat is None) != (lng is None):
            raise forms.ValidationError(
                "Координати доставки (широта і довгота) повинні бути вказані разом або обидві порожні."
            )
        if lat is not None and not (Decimal("-90") <= lat <= Decimal("90")):
            self.add_error("delivery_lat", "Широта має бути в межах від -90 до 90.")
        if lng is not None and not (Decimal("-180") <= lng <= Decimal("180")):
            self.add_error("delivery_lng", "Довгота має бути в межах від -180 до 180.")
        return cleaned


@admin.register(ClientProfile)
class ClientProfileAdmin(admin.ModelAdmin):
    form = ClientProfileAdminForm
    list_display = ("user", "delivery_address_text", "delivery_lat", "delivery_lng")
    search_fields = ("user__email", "user__full_name", "delivery_address_text")
    raw_id_fields = ("user",)

    def has_delete_permission(self, request, obj=None) -> bool:
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions


class CourierProfileAdminForm(forms.ModelForm):
    """Validate courier role consistency and prevent PK reassignment in Admin."""

    class Meta:
        model = CourierProfile
        fields = "__all__"

    def clean(self):
        cleaned = super().clean()
        user = cleaned.get("user")
        if user is not None:
            if user.role != UserRole.COURIER:
                self.add_error("user", "Профіль кур'єра може належати лише користувачу з роллю «Кур'єр».")
            if self.instance.pk and user.pk != self.instance.pk:
                self.add_error("user", "Неможливо переприв'язати існуючий профіль кур'єра іншому користувачу.")
        return cleaned


@admin.register(CourierProfile)
class CourierProfileAdmin(admin.ModelAdmin):
    """Courier admin displaying derived balance/cash, verification, and finance service actions."""

    form = CourierProfileAdminForm

    list_display = (
        "user",
        "courier_verified_display",
        "transport_type",
        "is_online",
        "current_balance_display",
        "cash_on_hand_display",
        "quick_actions_column",
    )
    list_filter = ("transport_type", "is_online", "user__is_verified", "user__is_active")
    search_fields = ("user__email", "user__full_name", "user__phone")
    readonly_fields = (
        "quick_actions_panel",
        "courier_verified_display",
        "is_online",
        "online_changed_at",
        "current_balance_display",
        "cash_on_hand_display",
    )
    fieldsets = (
        ("Швидкі дії адміністратора", {"fields": ("quick_actions_panel",)}),
        (
            "Профіль кур'єра",
            {
                "fields": (
                    "user",
                    "courier_verified_display",
                    "transport_type",
                    "is_online",
                    "online_changed_at",
                    "payout_details",
                )
            },
        ),
        (
            "Фінансовий стан",
            {"fields": ("current_balance_display", "cash_on_hand_display")},
        ),
    )
    raw_id_fields = ("user",)
    actions = (
        "action_record_courier_payout",
        "action_accept_cash_with_netting",
    )

    def has_delete_permission(self, request, obj=None) -> bool:
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions

    def get_urls(self):
        custom = [
            path(
                "<int:courier_id>/quick-verify/",
                self.admin_site.admin_view(self.quick_verify_courier_view),
                name="accounts_courierprofile_quick_verify",
            ),
            path(
                "<int:courier_id>/quick-payout/",
                self.admin_site.admin_view(self.quick_payout_view),
                name="accounts_courierprofile_quick_payout",
            ),
            path(
                "<int:courier_id>/quick-cash/",
                self.admin_site.admin_view(self.quick_cash_view),
                name="accounts_courierprofile_quick_cash",
            ),
        ]
        return custom + super().get_urls()

    def quick_verify_courier_view(self, request, courier_id: int):
        profile = get_object_or_404(CourierProfile.objects.select_related("user"), pk=courier_id)
        fallback = reverse("admin:accounts_courierprofile_change", args=[courier_id])
        if request.method != "POST":
            return render(
                request,
                "admin/actions/confirm_quick_action.html",
                {
                    **self.admin_site.each_context(request),
                    "title": f"Верифікація кур'єра {profile.user.full_name}",
                    "description": (
                        f"Підтвердити верифікацію кур'єра {profile.user.full_name} "
                        f"({profile.user.email})?"
                    ),
                    "confirm_label": "Верифікувати кур'єра",
                    "next_url": get_safe_redirect_url(request, fallback),
                    "opts": self.model._meta,
                },
            )
        try:
            verify_user(profile.user, actor=request.user)
        except DomainError as exc:
            self.message_user(request, exc.message, level=messages.ERROR)
        else:
            self.message_user(
                request,
                f"Кур'єра {profile.user.full_name} ({profile.user.email}) верифіковано!",
                level=messages.SUCCESS,
            )
        return safe_referer_redirect(request, fallback)

    def quick_payout_view(self, request, courier_id: int):
        courier = get_object_or_404(CourierProfile.objects.select_related("user"), pk=courier_id)
        balance = get_courier_balance(courier)
        cash_on_hand = get_courier_cash_on_hand(courier)
        error_message = ""
        amount_value = f"{balance:.2f}" if balance > 0 else ""
        memo_value = ""
        if request.method == "POST":
            amount_value = (request.POST.get("amount") or "").strip()
            memo_value = (request.POST.get("memo") or "").strip()
            try:
                entry = record_courier_payout(courier, amount_value, request.user, memo=memo_value)
            except DomainError as exc:
                error_message = exc.message
            else:
                self.message_user(
                    request,
                    f"Зафіксовано виплату кур'єру {courier.user.full_name} на {-entry.amount:.2f} грн (проводка #{entry.pk}).",
                    level=messages.SUCCESS,
                )
                return redirect(reverse("admin:accounts_courierprofile_change", args=[courier_id]))
        return render(
            request,
            "admin/actions/courier_payout.html",
            {
                **self.admin_site.each_context(request),
                "title": f"Виплата кур'єру: {courier.user.full_name}",
                "courier": courier,
                "balance": balance,
                "cash_on_hand": cash_on_hand,
                "amount_value": amount_value,
                "memo_value": memo_value,
                "error_message": error_message,
                "opts": self.model._meta,
                "action_name": "",
                "selected_ids": [str(courier.pk)],
            },
        )

    def quick_cash_view(self, request, courier_id: int):
        courier = get_object_or_404(CourierProfile.objects.select_related("user"), pk=courier_id)
        balance = get_courier_balance(courier)
        cash_on_hand = get_courier_cash_on_hand(courier)
        error_message = ""
        counted_value = f"{cash_on_hand:.2f}" if cash_on_hand > 0 else ""
        retained_value = "0.00"
        memo_value = ""
        if request.method == "POST":
            counted_value = (request.POST.get("counted") or "").strip()
            retained_value = (request.POST.get("retained") or "").strip() or "0.00"
            memo_value = (request.POST.get("memo") or "").strip()
            try:
                handover_entry, _ = accept_cash_with_netting(
                    courier,
                    counted=counted_value,
                    retained=retained_value,
                    admin=request.user,
                    memo=memo_value,
                )
            except DomainError as exc:
                error_message = exc.message
            else:
                self.message_user(
                    request,
                    f"Прийнято готівку від {courier.user.full_name} на {handover_entry.amount:.2f} грн (проводка #{handover_entry.pk}).",
                    level=messages.SUCCESS,
                )
                return redirect(reverse("admin:accounts_courierprofile_change", args=[courier_id]))
        return render(
            request,
            "admin/actions/courier_cash_handover.html",
            {
                **self.admin_site.each_context(request),
                "title": f"Приймання готівки: {courier.user.full_name}",
                "courier": courier,
                "balance": balance,
                "cash_on_hand": cash_on_hand,
                "counted_value": counted_value,
                "retained_value": retained_value,
                "memo_value": memo_value,
                "error_message": error_message,
                "opts": self.model._meta,
                "action_name": "",
                "selected_ids": [str(courier.pk)],
            },
        )

    @admin.display(description="Верифікований", boolean=True)
    def courier_verified_display(self, obj: CourierProfile) -> bool:
        return bool(obj.user_id and obj.user.is_verified)

    @admin.display(description="Швидкі дії")
    def quick_actions_column(self, obj: CourierProfile) -> str:
        parts = []
        if obj.user_id and not obj.user.is_verified:
            v_url = reverse("admin:accounts_courierprofile_quick_verify", args=[obj.pk])
            parts.append(
                format_html(
                    '<a class="button" href="{}" data-admin-post="1" style="background:#198754;color:#fff;margin-right:4px;">✓ Верифікувати</a>',
                    v_url,
                )
            )
        c_url = reverse("admin:accounts_courierprofile_quick_cash", args=[obj.pk])
        p_url = reverse("admin:accounts_courierprofile_quick_payout", args=[obj.pk])
        parts.append(
            format_html('<a class="button" href="{}" style="margin-right:4px;">Прийняти готівку</a>', c_url)
        )
        parts.append(format_html('<a class="button" href="{}">Виплата</a>', p_url))
        return format_html_join("", "{}", ((p,) for p in parts))

    @admin.display(description="Керування кур'єром")
    def quick_actions_panel(self, obj: CourierProfile) -> str:
        if not obj or not obj.pk:
            return "Збережіть профіль кур'єра, щоб відкрити швидкі дії."
        return self.quick_actions_column(obj)

    @admin.display(description="Поточний баланс (грн)")
    def current_balance_display(self, obj: CourierProfile) -> str:
        if obj.pk is None:
            return "0.00 грн"
        return f"{get_courier_balance(obj):.2f} грн"

    @admin.display(description="Готівка на руках (грн)")
    def cash_on_hand_display(self, obj: CourierProfile) -> str:
        if obj.pk is None:
            return "0.00 грн"
        return f"{get_courier_cash_on_hand(obj):.2f} грн"

    @admin.action(description="Зафіксувати виплату кур'єру")
    def action_record_courier_payout(self, request, queryset):
        couriers = list(queryset.select_related("user"))
        if len(couriers) != 1:
            self.message_user(
                request,
                "Для фіксації виплати оберіть рівно одного кур'єра.",
                level=messages.ERROR,
            )
            return None

        courier = couriers[0]
        balance = get_courier_balance(courier)
        cash_on_hand = get_courier_cash_on_hand(courier)
        error_message = ""
        amount_value = ""
        memo_value = ""

        if "apply" in request.POST:
            amount_value = (request.POST.get("amount") or "").strip()
            memo_value = (request.POST.get("memo") or "").strip()
            try:
                entry = record_courier_payout(
                    courier,
                    amount=amount_value,
                    admin=request.user,
                    memo=memo_value,
                )
            except DomainError as exc:
                error_message = exc.message
            else:
                self.message_user(
                    request,
                    f"Виплату кур'єру {courier.user.full_name} на суму "
                    f"{abs(entry.amount):.2f} грн успішно зафіксовано (проводка #{entry.pk}).",
                    level=messages.SUCCESS,
                )
                return None

        context = {
            **self.admin_site.each_context(request),
            "title": f"Зафіксувати виплату кур'єру — {courier.user.full_name}",
            "opts": self.model._meta,
            "action_name": "action_record_courier_payout",
            "selected_ids": [str(courier.pk)],
            "courier": courier,
            "balance": balance,
            "cash_on_hand": cash_on_hand,
            "amount_value": amount_value,
            "memo_value": memo_value,
            "error_message": error_message,
        }
        return render(request, "admin/actions/courier_payout.html", context)

    @admin.action(description="Прийняти готівку / взаємозалік")
    def action_accept_cash_with_netting(self, request, queryset):
        couriers = list(queryset.select_related("user"))
        if len(couriers) != 1:
            self.message_user(
                request,
                "Для приймання готівки або взаємозаліку оберіть рівно одного кур'єра.",
                level=messages.ERROR,
            )
            return None

        courier = couriers[0]
        balance = get_courier_balance(courier)
        cash_on_hand = get_courier_cash_on_hand(courier)
        error_message = ""
        counted_value = f"{cash_on_hand:.2f}" if "apply" not in request.POST else ""
        retained_value = "0.00" if "apply" not in request.POST else ""
        memo_value = ""

        if "apply" in request.POST:
            counted_value = (request.POST.get("counted") or "").strip()
            retained_value = (request.POST.get("retained") or "0.00").strip() or "0.00"
            memo_value = (request.POST.get("memo") or "").strip()
            try:
                handover_entry, payout_entry = accept_cash_with_netting(
                    courier,
                    counted=counted_value,
                    retained=retained_value,
                    admin=request.user,
                    memo=memo_value,
                )
            except DomainError as exc:
                error_message = exc.message
            else:
                if payout_entry is not None:
                    self.message_user(
                        request,
                        f"Прийнято готівку із взаємозаліком від {courier.user.full_name}: "
                        f"облікова здача {handover_entry.amount:.2f} грн "
                        f"(проводка #{handover_entry.pk}), утримано винагороди "
                        f"{abs(payout_entry.amount):.2f} грн (проводка #{payout_entry.pk}).",
                        level=messages.SUCCESS,
                    )
                else:
                    self.message_user(
                        request,
                        f"Прийнято готівку від {courier.user.full_name} на суму "
                        f"{handover_entry.amount:.2f} грн (проводка #{handover_entry.pk}).",
                        level=messages.SUCCESS,
                    )
                return None

        context = {
            **self.admin_site.each_context(request),
            "title": f"Прийняти готівку / взаємозалік — {courier.user.full_name}",
            "opts": self.model._meta,
            "action_name": "action_accept_cash_with_netting",
            "selected_ids": [str(courier.pk)],
            "courier": courier,
            "balance": balance,
            "cash_on_hand": cash_on_hand,
            "counted_value": counted_value,
            "retained_value": retained_value,
            "memo_value": memo_value,
            "error_message": error_message,
        }
        return render(request, "admin/actions/courier_cash_handover.html", context)
