"""Forms for catalog address selection, partner venue profile, schedule, and menu CRUD."""

from __future__ import annotations

from datetime import time

from django import forms

from catalog.models import (
    ModifierSelectionType,
    VenueCategory,
    Weekday,
    WorkingHours,
    WorkingHoursMode,
)
from core.exceptions import ValidationFailed
from core.geo import validate_coordinates
from core.money import MONEY_ZERO, money
from core.validators import validate_image_file, validate_ua_phone


class CatalogAddressForm(forms.Form):
    """Client/guest delivery address selection form backed by Leaflet map coordinates."""

    delivery_address_text = forms.CharField(
        label="Уточнення адреси (вулиця, будинок)",
        max_length=255,
        required=False,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "placeholder": "Наприклад: вул. Хрещатик, 1, під'їзд 2",
            }
        ),
    )
    delivery_lat = forms.DecimalField(
        label="Широта",
        max_digits=9,
        decimal_places=6,
        required=True,
        error_messages={"required": "Оберіть точку адреси доставки на карті."},
        widget=forms.HiddenInput(),
    )
    delivery_lng = forms.DecimalField(
        label="Довгота",
        max_digits=9,
        decimal_places=6,
        required=True,
        error_messages={"required": "Оберіть точку адреси доставки на карті."},
        widget=forms.HiddenInput(),
    )

    def clean(self):
        cleaned_data = super().clean()
        lat = cleaned_data.get("delivery_lat")
        lng = cleaned_data.get("delivery_lng")
        if lat is not None and lng is not None:
            try:
                validate_coordinates(lat, lng)
            except ValidationFailed as exc:
                raise forms.ValidationError(exc.message) from exc
        return cleaned_data


class VenueProfileForm(forms.Form):
    """Form for creating or editing a partner's venue profile."""

    name = forms.CharField(
        label="Назва закладу",
        max_length=150,
        widget=forms.TextInput(
            attrs={"class": "form-control", "placeholder": "Піцерія Неаполь", "required": True}
        ),
    )
    category = forms.ModelChoiceField(
        label="Категорія",
        queryset=VenueCategory.objects.none(),
        empty_label="Оберіть категорію",
        widget=forms.Select(attrs={"class": "form-select", "required": True}),
    )
    description = forms.CharField(
        label="Опис закладу",
        required=False,
        widget=forms.Textarea(
            attrs={
                "class": "form-control",
                "rows": 3,
                "placeholder": "Короткий опис кухні або асортименту закладу",
            }
        ),
    )
    phone = forms.CharField(
        label="Контактний телефон",
        max_length=13,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "placeholder": "+380501234567",
                "pattern": r"^\+380[0-9]{9}$",
                "required": True,
            }
        ),
    )
    logo = forms.ImageField(
        label="Логотип закладу",
        required=False,
        validators=[validate_image_file],
        help_text="Формат JPEG або PNG, розмір до 2 МБ.",
        widget=forms.FileInput(
            attrs={"class": "form-control", "accept": "image/jpeg,image/png"}
        ),
    )
    remove_logo = forms.BooleanField(
        label="Видалити поточний логотип",
        required=False,
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )
    address_text = forms.CharField(
        label="Адреса закладу",
        max_length=255,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "placeholder": "м. Київ, вул. Велика Васильківська, 10",
                "required": True,
            }
        ),
    )
    latitude = forms.DecimalField(
        label="Широта",
        max_digits=9,
        decimal_places=6,
        required=True,
        error_messages={"required": "Позначте розташування закладу на карті."},
        widget=forms.HiddenInput(),
    )
    longitude = forms.DecimalField(
        label="Довгота",
        max_digits=9,
        decimal_places=6,
        required=True,
        error_messages={"required": "Позначте розташування закладу на карті."},
        widget=forms.HiddenInput(),
    )
    min_order_amount = forms.DecimalField(
        label="Мінімальна сума замовлення (грн)",
        max_digits=10,
        decimal_places=2,
        required=False,
        min_value=MONEY_ZERO,
        help_text="Порожньо = діє глобальна мінімальна сума платформи (сума товарів без доставки).",
        widget=forms.NumberInput(
            attrs={"class": "form-control", "step": "0.01", "min": "0", "placeholder": "Напр. 150.00"}
        ),
    )
    default_prep_minutes = forms.IntegerField(
        label="Орієнтовний час приготування (хв)",
        min_value=5,
        max_value=240,
        initial=25,
        required=False,
        help_text="Показується клієнтам у каталозі та підставляється при підтвердженні замовлення.",
        widget=forms.NumberInput(
            attrs={"class": "form-control", "min": "5", "max": "240", "placeholder": "25"}
        ),
    )
    payout_details = forms.CharField(
        label="Реквізити для виплат (IBAN або номер картки)",
        max_length=120,
        required=False,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "placeholder": "UA213223130000026007233566001",
            }
        ),
    )

    def __init__(self, *args, current_category_id: int | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        qs = VenueCategory.objects.filter(is_active=True)
        if current_category_id is not None:
            qs = VenueCategory.objects.filter(is_active=True) | VenueCategory.objects.filter(
                pk=current_category_id
            )
        self.fields["category"].queryset = qs.distinct().order_by("sort_order", "name")

    def clean_name(self) -> str:
        name = (self.cleaned_data.get("name") or "").strip()
        if not name:
            raise forms.ValidationError("Вкажіть назву закладу.")
        return name

    def clean_phone(self) -> str:
        phone = (self.cleaned_data.get("phone") or "").strip()
        validate_ua_phone(phone)
        return phone

    def clean_address_text(self) -> str:
        addr = (self.cleaned_data.get("address_text") or "").strip()
        if not addr:
            raise forms.ValidationError("Вкажіть текстову адресу закладу.")
        return addr

    def clean(self):
        cleaned_data = super().clean()
        lat = cleaned_data.get("latitude")
        lng = cleaned_data.get("longitude")
        if lat is not None and lng is not None:
            try:
                validate_coordinates(lat, lng)
            except ValidationFailed as exc:
                raise forms.ValidationError(exc.message) from exc
        return cleaned_data


class WorkingHoursDayForm(forms.Form):
    """Single-day row in the partner's 7-day working hours form."""

    weekday = forms.IntegerField(widget=forms.HiddenInput())
    mode = forms.ChoiceField(
        label="Режим",
        choices=WorkingHoursMode.choices,
        widget=forms.Select(attrs={"class": "form-select form-select-sm sd-schedule-mode"}),
    )
    opens_at = forms.TimeField(
        label="Відкриття",
        required=False,
        input_formats=["%H:%M", "%H:%M:%S"],
        widget=forms.TimeInput(
            format="%H:%M",
            attrs={"type": "time", "class": "form-control form-control-sm sd-schedule-time"},
        ),
    )
    closes_at = forms.TimeField(
        label="Закриття",
        required=False,
        input_formats=["%H:%M", "%H:%M:%S"],
        widget=forms.TimeInput(
            format="%H:%M",
            attrs={"type": "time", "class": "form-control form-control-sm sd-schedule-time"},
        ),
    )

    @property
    def weekday_label(self) -> str:
        raw = self.initial.get("weekday")
        if raw is None and self.data:
            raw = self.data.get(self.add_prefix("weekday"))
        try:
            return Weekday(int(raw)).label
        except (TypeError, ValueError):
            return ""

    def clean(self):
        cleaned_data = super().clean()
        mode = cleaned_data.get("mode")
        opens_at: time | None = cleaned_data.get("opens_at")
        closes_at: time | None = cleaned_data.get("closes_at")

        if mode == WorkingHoursMode.HOURS:
            if opens_at is None or closes_at is None:
                raise forms.ValidationError(
                    "Для режиму «За графіком» необхідно вказати час відкриття та закриття."
                )
            if opens_at == closes_at:
                raise forms.ValidationError(
                    "Час відкриття та закриття не можуть збігатися (оберіть «Цілодобово»)."
                )
        else:
            cleaned_data["opens_at"] = None
            cleaned_data["closes_at"] = None
        return cleaned_data


def build_schedule_forms(
    venue_hours: list[WorkingHours],
    data=None,
) -> list[WorkingHoursDayForm]:
    """Build 7 prefixed day forms ordered Mon (0) .. Sun (6)."""
    by_day = {row.weekday: row for row in venue_hours}
    forms_list: list[WorkingHoursDayForm] = []
    for weekday in Weekday.values:
        existing = by_day.get(weekday)
        initial = {
            "weekday": weekday,
            "mode": existing.mode if existing else WorkingHoursMode.CLOSED,
            "opens_at": existing.opens_at if existing else None,
            "closes_at": existing.closes_at if existing else None,
        }
        forms_list.append(
            WorkingHoursDayForm(
                data=data,
                initial=initial,
                prefix=f"day_{weekday}",
            )
        )
    return forms_list


class MenuSectionForm(forms.Form):
    name = forms.CharField(
        label="Назва розділу",
        max_length=100,
        widget=forms.TextInput(
            attrs={"class": "form-control", "placeholder": "Наприклад: Піца", "required": True}
        ),
    )
    sort_order = forms.IntegerField(
        label="Порядок сортування",
        min_value=0,
        max_value=32767,
        initial=0,
        required=False,
        widget=forms.NumberInput(attrs={"class": "form-control", "min": "0", "max": "32767"}),
    )

    def clean_name(self) -> str:
        name = (self.cleaned_data.get("name") or "").strip()
        if not name:
            raise forms.ValidationError("Вкажіть назву розділу меню.")
        return name

    def clean_sort_order(self) -> int:
        val = self.cleaned_data.get("sort_order")
        return 0 if val is None else val


class MenuItemForm(forms.Form):
    section = forms.ModelChoiceField(
        label="Розділ меню",
        queryset=None,
        widget=forms.Select(attrs={"class": "form-select", "required": True}),
    )
    name = forms.CharField(
        label="Назва позиції",
        max_length=150,
        widget=forms.TextInput(
            attrs={"class": "form-control", "placeholder": "Маргарита", "required": True}
        ),
    )
    description = forms.CharField(
        label="Опис",
        required=False,
        widget=forms.Textarea(
            attrs={"class": "form-control", "rows": 2, "placeholder": "Склад або примітка"}
        ),
    )
    price = forms.DecimalField(
        label="Ціна (грн)",
        max_digits=10,
        decimal_places=2,
        min_value=MONEY_ZERO,
        widget=forms.NumberInput(
            attrs={
                "class": "form-control",
                "step": "0.01",
                "min": "0",
                "placeholder": "185.00",
                "required": True,
            }
        ),
    )
    photo = forms.ImageField(
        label="Фото позиції",
        required=False,
        validators=[validate_image_file],
        help_text="JPEG або PNG, до 2 МБ.",
        widget=forms.FileInput(
            attrs={"class": "form-control", "accept": "image/jpeg,image/png"}
        ),
    )
    remove_photo = forms.BooleanField(
        label="Видалити поточне фото",
        required=False,
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )
    is_available = forms.BooleanField(
        label="В наявності (не в стоп-листі)",
        required=False,
        initial=True,
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )
    sort_order = forms.IntegerField(
        label="Порядок",
        min_value=0,
        max_value=32767,
        initial=0,
        required=False,
        widget=forms.NumberInput(attrs={"class": "form-control", "min": "0", "max": "32767"}),
    )

    def __init__(self, *args, sections_qs, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["section"].queryset = sections_qs

    def clean_name(self) -> str:
        name = (self.cleaned_data.get("name") or "").strip()
        if not name:
            raise forms.ValidationError("Вкажіть назву позиції.")
        return name

    def clean_price(self):
        val = self.cleaned_data.get("price")
        if val is None:
            return val
        return money(val)

    def clean_sort_order(self) -> int:
        val = self.cleaned_data.get("sort_order")
        return 0 if val is None else val


class ModifierGroupForm(forms.Form):
    name = forms.CharField(
        label="Назва групи",
        max_length=100,
        widget=forms.TextInput(
            attrs={"class": "form-control", "placeholder": "Наприклад: Розмір", "required": True}
        ),
    )
    selection_type = forms.ChoiceField(
        label="Тип вибору",
        choices=ModifierSelectionType.choices,
        initial=ModifierSelectionType.SINGLE,
        widget=forms.Select(attrs={"class": "form-select", "required": True}),
    )
    is_required = forms.BooleanField(
        label="Обов'язковий вибір",
        required=False,
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )
    sort_order = forms.IntegerField(
        label="Порядок",
        min_value=0,
        max_value=32767,
        initial=0,
        required=False,
        widget=forms.NumberInput(attrs={"class": "form-control", "min": "0", "max": "32767"}),
    )

    def clean_name(self) -> str:
        name = (self.cleaned_data.get("name") or "").strip()
        if not name:
            raise forms.ValidationError("Вкажіть назву групи модифікаторів.")
        return name

    def clean_sort_order(self) -> int:
        val = self.cleaned_data.get("sort_order")
        return 0 if val is None else val


class ModifierForm(forms.Form):
    name = forms.CharField(
        label="Назва модифікатора",
        max_length=100,
        widget=forms.TextInput(
            attrs={"class": "form-control", "placeholder": "Наприклад: Велика 40 см", "required": True}
        ),
    )
    price_delta = forms.DecimalField(
        label="Надбавка до ціни (грн)",
        max_digits=10,
        decimal_places=2,
        min_value=MONEY_ZERO,
        initial=MONEY_ZERO,
        widget=forms.NumberInput(
            attrs={
                "class": "form-control",
                "step": "0.01",
                "min": "0",
                "placeholder": "0.00",
                "required": True,
            }
        ),
    )
    is_available = forms.BooleanField(
        label="В наявності",
        required=False,
        initial=True,
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )
    sort_order = forms.IntegerField(
        label="Порядок",
        min_value=0,
        max_value=32767,
        initial=0,
        required=False,
        widget=forms.NumberInput(attrs={"class": "form-control", "min": "0", "max": "32767"}),
    )

    def clean_name(self) -> str:
        name = (self.cleaned_data.get("name") or "").strip()
        if not name:
            raise forms.ValidationError("Вкажіть назву модифікатора.")
        return name

    def clean_price_delta(self):
        val = self.cleaned_data.get("price_delta")
        if val is None:
            return MONEY_ZERO
        return money(val)

    def clean_sort_order(self) -> int:
        val = self.cleaned_data.get("sort_order")
        return 0 if val is None else val
