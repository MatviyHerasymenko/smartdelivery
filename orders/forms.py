"""Django forms for checkout and cart actions (Stage 3)."""

from __future__ import annotations

from django import forms

from core.validators import validate_ua_phone
from orders.constants import PaymentMethod


class CheckoutForm(forms.Form):
    """Order checkout form: contact phone (+380XXXXXXXXX), payment method (cash/card demo), comment.

    Prices are never included in this form — all totals are calculated server-side.
    """

    checkout_token = forms.UUIDField(widget=forms.HiddenInput())
    delivery_lat = forms.DecimalField(
        max_digits=9,
        decimal_places=6,
        widget=forms.HiddenInput(),
    )
    delivery_lng = forms.DecimalField(
        max_digits=9,
        decimal_places=6,
        widget=forms.HiddenInput(),
    )
    delivery_address_text = forms.CharField(
        label="Вулиця та номер будинку",
        max_length=255,
        required=False,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "placeholder": "Наприклад: вул. Хрещатик, 10",
            }
        ),
    )
    delivery_entrance = forms.CharField(
        label="Під'їзд",
        max_length=16,
        required=False,
        widget=forms.TextInput(
            attrs={"class": "form-control", "placeholder": "Напр. 2"}
        ),
    )
    delivery_floor = forms.CharField(
        label="Поверх",
        max_length=16,
        required=False,
        widget=forms.TextInput(
            attrs={"class": "form-control", "placeholder": "Напр. 5"}
        ),
    )
    delivery_apartment = forms.CharField(
        label="Квартира / офіс",
        max_length=32,
        required=False,
        widget=forms.TextInput(
            attrs={"class": "form-control", "placeholder": "Напр. 42"}
        ),
    )
    delivery_intercom = forms.CharField(
        label="Домофон / код воріт",
        max_length=32,
        required=False,
        widget=forms.TextInput(
            attrs={"class": "form-control", "placeholder": "Напр. 42К"}
        ),
    )
    contact_phone = forms.CharField(
        label="Контактний телефон",
        max_length=13,
        required=True,
        validators=[validate_ua_phone],
        widget=forms.TextInput(
            attrs={
                "class": "form-control js-ua-phone",
                "placeholder": "+380XXXXXXXXX",
                "inputmode": "tel",
                "autocomplete": "tel",
                "data-ua-phone": "true",
            }
        ),
        help_text="Формат: +380XXXXXXXXX (обов'язково для зв'язку кур'єра).",
    )
    payment_method = forms.ChoiceField(
        label="Спосіб оплати",
        choices=PaymentMethod.choices,
        initial=PaymentMethod.CASH,
        widget=forms.RadioSelect(attrs={"class": "form-check-input"}),
    )
    cash_change_from = forms.DecimalField(
        label="Решта з купюри (грн, необов'язково)",
        max_digits=10,
        decimal_places=2,
        required=False,
        widget=forms.NumberInput(
            attrs={
                "class": "form-control",
                "step": "0.01",
                "min": "0",
                "placeholder": "Наприклад: 500 або 1000 (порожньо = без решти)",
            }
        ),
    )
    customer_comment = forms.CharField(
        label="Коментар для закладу (кухня)",
        max_length=500,
        required=False,
        widget=forms.Textarea(
            attrs={
                "class": "form-control",
                "rows": 2,
                "placeholder": "Побажання до страв: без цибулі, прибори на 2 персони тощо",
            }
        ),
    )
    courier_comment = forms.CharField(
        label="Коментар для кур'єра",
        max_length=300,
        required=False,
        widget=forms.Textarea(
            attrs={
                "class": "form-control",
                "rows": 2,
                "placeholder": "Як знайти під'їзд, чи працює ліфт, зателефонувати біля шлагбауму",
            }
        ),
    )

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        # Pre-populate contact_phone and saved structured address from client profile.
        if user is not None and not self.is_bound:
            if not self.initial.get("contact_phone") and getattr(user, "phone", ""):
                self.initial["contact_phone"] = user.phone
            profile = getattr(user, "client_profile", None)
            if profile is None:
                from accounts.models import ClientProfile

                profile = ClientProfile.objects.filter(user=user).first()
            if profile is not None:
                for form_field, model_field in (
                    ("delivery_entrance", "delivery_entrance"),
                    ("delivery_floor", "delivery_floor"),
                    ("delivery_apartment", "delivery_apartment"),
                    ("delivery_intercom", "delivery_intercom"),
                    ("courier_comment", "courier_notes"),
                ):
                    if not self.initial.get(form_field) and getattr(profile, model_field, ""):
                        self.initial[form_field] = getattr(profile, model_field)

    def clean_contact_phone(self) -> str:
        return (self.cleaned_data.get("contact_phone") or "").strip()

    def clean_delivery_address_text(self) -> str:
        return (self.cleaned_data.get("delivery_address_text") or "").strip()

    def clean_delivery_entrance(self) -> str:
        return (self.cleaned_data.get("delivery_entrance") or "").strip()

    def clean_delivery_floor(self) -> str:
        return (self.cleaned_data.get("delivery_floor") or "").strip()

    def clean_delivery_apartment(self) -> str:
        return (self.cleaned_data.get("delivery_apartment") or "").strip()

    def clean_delivery_intercom(self) -> str:
        return (self.cleaned_data.get("delivery_intercom") or "").strip()

    def clean_customer_comment(self) -> str:
        return (self.cleaned_data.get("customer_comment") or "").strip()

    def clean_courier_comment(self) -> str:
        return (self.cleaned_data.get("courier_comment") or "").strip()

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("payment_method") == PaymentMethod.CARD:
            cleaned["cash_change_from"] = None
        return cleaned
