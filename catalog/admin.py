"""Django Admin configuration for catalog categories, venues, schedules, and menus."""

from __future__ import annotations

from decimal import Decimal

from django import forms
from django.contrib import admin, messages
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path, reverse
from django.utils.html import format_html, format_html_join

from accounts.models import UserRole
from accounts.services import verify_user
from catalog.models import (
    MenuItem,
    MenuSection,
    Modifier,
    ModifierGroup,
    Venue,
    VenueCategory,
    WorkingHours,
    WorkingHoursMode,
)
from catalog.services import (
    delete_modifier,
    delete_modifier_group,
    set_venue_active,
)
from core.exceptions import DomainError
from core.http import get_safe_redirect_url, safe_referer_redirect
from core.models import PlatformSettings
from core.money import MAX_MONEY_AMOUNT
from finance.selectors import get_venue_balance
from finance.services import record_partner_payout


@admin.register(VenueCategory)
class VenueCategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "slug", "sort_order", "is_active")
    list_filter = ("is_active",)
    search_fields = ("name", "slug")
    prepopulated_fields = {"slug": ("name",)}
    ordering = ("sort_order", "name")


class WorkingHoursInlineForm(forms.ModelForm):
    """Validate WorkingHours mode/time invariants matching PostgreSQL CHECK constraints."""

    class Meta:
        model = WorkingHours
        fields = "__all__"

    def clean(self):
        cleaned = super().clean()
        mode = cleaned.get("mode")
        opens_at = cleaned.get("opens_at")
        closes_at = cleaned.get("closes_at")
        if mode == WorkingHoursMode.HOURS:
            if opens_at is None or closes_at is None:
                raise forms.ValidationError(
                    "Для режиму «За годинами» потрібно вказати час відкриття і закриття."
                )
            if opens_at == closes_at:
                raise forms.ValidationError(
                    "Час відкриття та закриття не можуть збігатися (для 24/7 оберіть режим «Цілодобово»)."
                )
        elif mode in (WorkingHoursMode.CLOSED, WorkingHoursMode.ALL_DAY):
            cleaned["opens_at"] = None
            cleaned["closes_at"] = None
        return cleaned


class WorkingHoursInline(admin.TabularInline):
    model = WorkingHours
    form = WorkingHoursInlineForm
    extra = 0
    max_num = 7
    ordering = ("weekday",)


class MenuSectionInline(admin.TabularInline):
    model = MenuSection
    extra = 0
    ordering = ("sort_order", "id")


class VenueAdminForm(forms.ModelForm):
    """Validate Venue numeric/coordinate CHECKs and enforce A10 active-order coordinate freeze."""

    class Meta:
        model = Venue
        fields = "__all__"

    def clean(self):
        cleaned = super().clean()
        owner = cleaned.get("owner")
        if owner is not None:
            if owner.role != UserRole.PARTNER:
                self.add_error(
                    "owner",
                    "Власником закладу може бути лише користувач із роллю «Партнер».",
                )
            if self.instance.pk and owner.pk != self.instance.owner_id:
                self.add_error(
                    "owner",
                    "Неможливо змінити власника вже створеного закладу.",
                )
        commission = cleaned.get("commission_percent_override")
        if commission is not None and not (Decimal("0.00") <= commission <= Decimal("100.00")):
            self.add_error(
                "commission_percent_override",
                "Індивідуальна комісія має бути в межах від 0.00 до 100.00%.",
            )
        min_order = cleaned.get("min_order_amount")
        if min_order is not None:
            if min_order < Decimal("0.00"):
                self.add_error("min_order_amount", "Мінімальна сума замовлення не може бути від'ємною.")
            elif min_order > MAX_MONEY_AMOUNT:
                self.add_error(
                    "min_order_amount",
                    f"Мінімальна сума замовлення не може перевищувати {MAX_MONEY_AMOUNT} грн.",
                )
        prep = cleaned.get("default_prep_minutes")
        if prep is not None and not (5 <= prep <= 240):
            self.add_error(
                "default_prep_minutes",
                "Час приготування має бути в межах від 5 до 240 хв.",
            )
        lat = cleaned.get("latitude")
        lng = cleaned.get("longitude")
        if lat is not None and not (Decimal("-90") <= lat <= Decimal("90")):
            self.add_error("latitude", "Широта має бути в межах від -90 до 90.")
        if lng is not None and not (Decimal("-180") <= lng <= Decimal("180")):
            self.add_error("longitude", "Довгота має бути в межах від -180 до 180.")

        if self.instance.pk and lat is not None and lng is not None:
            coords_changed = (lat != self.instance.latitude) or (lng != self.instance.longitude)
            if coords_changed:
                from orders.constants import FINAL_STATUSES
                from orders.models import Order

                if Order.objects.filter(venue=self.instance).exclude(status__in=FINAL_STATUSES).exists():
                    raise forms.ValidationError(
                        "Неможливо змінити координати закладу, поки є активні замовлення."
                    )
        return cleaned


@admin.register(Venue)
class VenueAdmin(admin.ModelAdmin):
    """User-friendly Venue admin with organized fieldsets, owner verification, commission, and payouts."""

    form = VenueAdminForm

    list_display = (
        "name",
        "category",
        "owner",
        "owner_verified_display",
        "is_active",
        "effective_commission_display",
        "min_order_amount",
        "current_balance_display",
        "quick_actions_column",
    )
    list_filter = ("category", "is_active", "is_accepting_orders", "owner__is_verified")
    search_fields = ("name", "address_text", "phone", "owner__email", "owner__full_name")
    raw_id_fields = ("owner",)
    readonly_fields = (
        "quick_actions_panel",
        "owner_verified_display",
        "is_active",
        "effective_commission_display",
        "current_balance_display",
        "created_at",
        "updated_at",
    )
    fieldsets = (
        (
            "Швидкі дії адміністратора (верифікація партнера, активація, виплата)",
            {"fields": ("quick_actions_panel",)},
        ),
        (
            "Основна інформація про заклад",
            {
                "fields": (
                    "name",
                    "category",
                    "owner",
                    "owner_verified_display",
                    "phone",
                    "description",
                    "logo",
                    "is_active",
                    "is_accepting_orders",
                )
            },
        ),
        (
            "Комісія, мінімальне замовлення, час кухні та фінанси",
            {
                "description": (
                    "Щоб встановити індивідуальну комісію саме для цього закладу, заповніть поле "
                    "«Індивідуальна комісія (%)» і натисніть «Зберегти» знизу сторінки. "
                    "Залиште поле порожнім, щоб діяла глобальна комісія платформи."
                ),
                "fields": (
                    "effective_commission_display",
                    "commission_percent_override",
                    "min_order_amount",
                    "default_prep_minutes",
                    "payout_details",
                    "current_balance_display",
                ),
            },
        ),
        (
            "Адреса та координати",
            {"fields": ("address_text", "latitude", "longitude")},
        ),
        (
            "Службова інформація",
            {"fields": ("created_at", "updated_at")},
        ),
    )
    inlines = (WorkingHoursInline, MenuSectionInline)
    actions = (
        "action_verify_owners",
        "action_activate_venues",
        "action_deactivate_venues",
        "action_record_partner_payout",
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
                "<int:venue_id>/quick-verify-owner/",
                self.admin_site.admin_view(self.quick_verify_owner_view),
                name="catalog_venue_quick_verify_owner",
            ),
            path(
                "<int:venue_id>/quick-toggle-active/",
                self.admin_site.admin_view(self.quick_toggle_active_view),
                name="catalog_venue_quick_toggle_active",
            ),
            path(
                "<int:venue_id>/quick-payout/",
                self.admin_site.admin_view(self.quick_payout_view),
                name="catalog_venue_quick_payout",
            ),
        ]
        return custom + super().get_urls()

    def quick_verify_owner_view(self, request, venue_id: int):
        venue = get_object_or_404(Venue.objects.select_related("owner"), pk=venue_id)
        fallback = reverse("admin:catalog_venue_change", args=[venue_id])
        if request.method != "POST":
            return render(
                request,
                "admin/actions/confirm_quick_action.html",
                {
                    **self.admin_site.each_context(request),
                    "title": f"Верифікація власника закладу «{venue.name}»",
                    "description": (
                        f"Верифікувати партнера-власника закладу «{venue.name}» "
                        f"({venue.owner.email})?"
                    ),
                    "confirm_label": "Верифікувати партнера",
                    "next_url": get_safe_redirect_url(request, fallback),
                    "opts": self.model._meta,
                },
            )
        try:
            verify_user(venue.owner, actor=request.user)
        except DomainError as exc:
            self.message_user(request, exc.message, level=messages.ERROR)
        else:
            self.message_user(
                request,
                f"Партнера-власника закладу «{venue.name}» ({venue.owner.email}) верифіковано!",
                level=messages.SUCCESS,
            )
        return safe_referer_redirect(request, fallback)

    def quick_toggle_active_view(self, request, venue_id: int):
        venue = get_object_or_404(Venue, pk=venue_id)
        new_active = not venue.is_active
        fallback = reverse("admin:catalog_venue_change", args=[venue_id])
        if request.method != "POST":
            verb = "Активувати" if new_active else "Деактивувати"
            return render(
                request,
                "admin/actions/confirm_quick_action.html",
                {
                    **self.admin_site.each_context(request),
                    "title": f"{verb} заклад «{venue.name}»",
                    "description": f"{verb} заклад «{venue.name}» у каталозі платформи?",
                    "confirm_label": verb,
                    "next_url": get_safe_redirect_url(request, fallback),
                    "opts": self.model._meta,
                },
            )
        try:
            set_venue_active(venue, actor=request.user, is_active=new_active)
        except DomainError as exc:
            self.message_user(request, exc.message, level=messages.ERROR)
        else:
            label = "активовано" if new_active else "деактивовано"
            self.message_user(request, f"Заклад «{venue.name}» {label}.", level=messages.SUCCESS)
        return safe_referer_redirect(request, fallback)

    def quick_payout_view(self, request, venue_id: int):
        venue = get_object_or_404(Venue.objects.select_related("owner"), pk=venue_id)
        balance = get_venue_balance(venue)
        error_message = ""
        amount_value = f"{balance:.2f}" if balance > 0 else ""
        memo_value = ""
        if request.method == "POST":
            amount_value = (request.POST.get("amount") or "").strip()
            memo_value = (request.POST.get("memo") or "").strip()
            try:
                entry = record_partner_payout(venue, amount_value, request.user, memo=memo_value)
            except DomainError as exc:
                error_message = exc.message
            else:
                self.message_user(
                    request,
                    f"Зафіксовано виплату закладу «{venue.name}» на {-entry.amount:.2f} грн (проводка #{entry.pk}).",
                    level=messages.SUCCESS,
                )
                return redirect(reverse("admin:catalog_venue_change", args=[venue_id]))
        return render(
            request,
            "admin/actions/partner_payout.html",
            {
                **self.admin_site.each_context(request),
                "title": f"Виплата партнеру: {venue.name}",
                "venue": venue,
                "balance": balance,
                "amount_value": amount_value,
                "memo_value": memo_value,
                "error_message": error_message,
                "opts": self.model._meta,
                "action_name": "",
                "selected_ids": [str(venue.pk)],
            },
        )

    @admin.display(description="Верифікація партнера", boolean=True)
    def owner_verified_display(self, obj: Venue) -> bool:
        return bool(obj.owner_id and obj.owner.is_verified)

    @admin.display(description="Діюча комісія")
    def effective_commission_display(self, obj: Venue) -> str:
        if obj.commission_percent_override is not None:
            return f"{obj.commission_percent_override:.2f}% (індивідуальна)"
        global_rate = PlatformSettings.load().commission_percent
        return f"{global_rate:.2f}% (глобальна)"

    @admin.display(description="Швидкі дії")
    def quick_actions_column(self, obj: Venue) -> str:
        parts = []
        if obj.owner_id and not obj.owner.is_verified:
            v_url = reverse("admin:catalog_venue_quick_verify_owner", args=[obj.pk])
            parts.append(
                format_html(
                    '<a class="button" href="{}" data-admin-post="1" style="background:#198754;color:#fff;margin-right:4px;">✓ Верифікувати партнера</a>',
                    v_url,
                )
            )
        t_url = reverse("admin:catalog_venue_quick_toggle_active", args=[obj.pk])
        if obj.is_active:
            parts.append(
                format_html(
                    '<a class="button" href="{}" data-admin-post="1" style="background:#dc3545;color:#fff;margin-right:4px;">Деактивувати</a>',
                    t_url,
                )
            )
        else:
            parts.append(
                format_html(
                    '<a class="button" href="{}" data-admin-post="1" style="background:#0d6efd;color:#fff;margin-right:4px;">Активувати</a>',
                    t_url,
                )
            )
        p_url = reverse("admin:catalog_venue_quick_payout", args=[obj.pk])
        parts.append(format_html('<a class="button" href="{}">Виплата</a>', p_url))
        return format_html_join("", "{}", ((p,) for p in parts))

    @admin.display(description="Керування закладом")
    def quick_actions_panel(self, obj: Venue) -> str:
        if not obj or not obj.pk:
            return "Збережіть заклад, щоб відкрити швидкі дії."
        return self.quick_actions_column(obj)

    @admin.action(description="Верифікувати партнерів (власників) обраних закладів")
    def action_verify_owners(self, request, queryset):
        verified = 0
        for venue in queryset.select_related("owner"):
            try:
                if not venue.owner.is_verified:
                    verify_user(venue.owner, actor=request.user)
                    verified += 1
            except DomainError as exc:
                self.message_user(request, f"{venue.name}: {exc.message}", level=messages.ERROR)
        self.message_user(
            request,
            f"Верифіковано партнерів: {verified}.",
            level=messages.SUCCESS if verified else messages.INFO,
        )

    @admin.display(description="Поточний баланс (грн)")
    def current_balance_display(self, obj: Venue) -> str:
        if obj.pk is None:
            return "0.00 грн"
        return f"{get_venue_balance(obj):.2f} грн"

    @admin.action(description="Активувати обрані заклади")
    def action_activate_venues(self, request, queryset):
        updated = 0
        for venue in queryset:
            try:
                if not venue.is_active:
                    set_venue_active(venue, actor=request.user, is_active=True)
                    updated += 1
            except DomainError as exc:
                self.message_user(request, f"{venue.name}: {exc.message}", level=messages.ERROR)
        self.message_user(
            request,
            f"Активовано закладів: {updated}.",
            level=messages.SUCCESS if updated else messages.INFO,
        )

    @admin.action(description="Деактивувати обрані заклади")
    def action_deactivate_venues(self, request, queryset):
        updated = 0
        for venue in queryset:
            try:
                if venue.is_active:
                    set_venue_active(venue, actor=request.user, is_active=False)
                    updated += 1
            except DomainError as exc:
                self.message_user(request, f"{venue.name}: {exc.message}", level=messages.ERROR)
        self.message_user(
            request,
            f"Деактивовано закладів: {updated}.",
            level=messages.SUCCESS if updated else messages.INFO,
        )

    @admin.action(description="Зафіксувати виплату партнеру")
    def action_record_partner_payout(self, request, queryset):
        venues = list(queryset.select_related("owner"))
        if len(venues) != 1:
            self.message_user(
                request,
                "Для фіксації виплати оберіть рівно один заклад.",
                level=messages.ERROR,
            )
            return None

        venue = venues[0]
        balance = get_venue_balance(venue)
        error_message = ""
        amount_value = ""
        memo_value = ""

        if "apply" in request.POST:
            amount_value = (request.POST.get("amount") or "").strip()
            memo_value = (request.POST.get("memo") or "").strip()
            try:
                entry = record_partner_payout(
                    venue,
                    amount=amount_value,
                    admin=request.user,
                    memo=memo_value,
                )
            except DomainError as exc:
                error_message = exc.message
            else:
                self.message_user(
                    request,
                    f"Виплату закладу «{venue.name}» на суму "
                    f"{abs(entry.amount):.2f} грн успішно зафіксовано (проводка #{entry.pk}).",
                    level=messages.SUCCESS,
                )
                return None

        context = {
            **self.admin_site.each_context(request),
            "title": f"Зафіксувати виплату партнеру — {venue.name}",
            "opts": self.model._meta,
            "action_name": "action_record_partner_payout",
            "selected_ids": [str(venue.pk)],
            "venue": venue,
            "balance": balance,
            "amount_value": amount_value,
            "memo_value": memo_value,
            "error_message": error_message,
        }
        return render(request, "admin/actions/partner_payout.html", context)


@admin.register(MenuSection)
class MenuSectionAdmin(admin.ModelAdmin):
    list_display = ("name", "venue", "sort_order")
    list_filter = ("venue",)
    search_fields = ("name", "venue__name")


class MenuItemAdminForm(forms.ModelForm):
    class Meta:
        model = MenuItem
        fields = "__all__"

    def clean_price(self):
        price = self.cleaned_data.get("price")
        if price is not None:
            if price < Decimal("0.00"):
                raise forms.ValidationError("Ціна позиції не може бути від'ємною.")
            if price > MAX_MONEY_AMOUNT:
                raise forms.ValidationError(
                    f"Ціна позиції не може перевищувати {MAX_MONEY_AMOUNT} грн."
                )
        return price


class ModifierAdminForm(forms.ModelForm):
    class Meta:
        model = Modifier
        fields = "__all__"

    def clean_price_delta(self):
        delta = self.cleaned_data.get("price_delta")
        if delta is not None:
            if delta < Decimal("0.00"):
                raise forms.ValidationError("Надбавка до ціни не може бути від'ємною.")
            if delta > MAX_MONEY_AMOUNT:
                raise forms.ValidationError(
                    f"Надбавка до ціни не може перевищувати {MAX_MONEY_AMOUNT} грн."
                )
        return delta


@admin.register(MenuItem)
class MenuItemAdmin(admin.ModelAdmin):
    form = MenuItemAdminForm
    list_display = ("name", "section", "price", "is_available", "sort_order")
    list_filter = ("is_available", "section__venue")
    search_fields = ("name", "section__name", "section__venue__name")


@admin.register(ModifierGroup)
class ModifierGroupAdmin(admin.ModelAdmin):
    list_display = ("name", "menu_item", "selection_type", "is_required", "sort_order")
    list_filter = ("selection_type", "is_required")
    search_fields = ("name", "menu_item__name")

    def delete_model(self, request, obj: ModifierGroup) -> None:
        delete_modifier_group(obj, actor=request.user)

    def delete_queryset(self, request, queryset) -> None:
        for group in queryset.select_related("menu_item__section__venue"):
            delete_modifier_group(group, actor=request.user)


@admin.register(Modifier)
class ModifierAdmin(admin.ModelAdmin):
    form = ModifierAdminForm
    list_display = ("name", "group", "price_delta", "is_available", "sort_order")
    list_filter = ("is_available",)
    search_fields = ("name", "group__name", "group__menu_item__name")

    def delete_model(self, request, obj: Modifier) -> None:
        delete_modifier(obj, actor=request.user)

    def delete_queryset(self, request, queryset) -> None:
        for modifier in queryset.select_related("group__menu_item__section__venue"):
            delete_modifier(modifier, actor=request.user)
