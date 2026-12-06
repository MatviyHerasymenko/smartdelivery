"""Forms for authentication, role-based registration, profiles, and admin user management."""

from __future__ import annotations

from django import forms
from django.contrib.auth import authenticate
from django.contrib.auth.forms import ReadOnlyPasswordHashField
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils import timezone

from accounts.models import CourierTransportType, User, UserRole
from catalog.models import VenueCategory
from core.exceptions import ValidationFailed
from core.geo import validate_coordinates
from core.validators import validate_image_file, validate_ua_phone

PUBLIC_REGISTRATION_ROLES = [
    (UserRole.CLIENT, "Клієнт"),
    (UserRole.PARTNER, "Партнер (заклад)"),
    (UserRole.COURIER, "Кур'єр"),
]


class LoginForm(forms.Form):
    """Email + password login form without disclosing which credential failed."""

    email = forms.EmailField(
        label="Електронна пошта",
        max_length=254,
        widget=forms.EmailInput(
            attrs={
                "class": "form-control",
                "placeholder": "name@example.com",
                "autocomplete": "email",
                "required": True,
            }
        ),
    )
    password = forms.CharField(
        label="Пароль",
        strip=False,
        widget=forms.PasswordInput(
            attrs={
                "class": "form-control",
                "placeholder": "Введіть пароль",
                "autocomplete": "current-password",
                "required": True,
            }
        ),
    )

    def __init__(self, request=None, *args, **kwargs):
        self.request = request
        self.user_cache: User | None = None
        super().__init__(*args, **kwargs)

    def clean(self):
        cleaned_data = super().clean()
        email = User.objects.normalize_email(cleaned_data.get("email", ""))
        password = cleaned_data.get("password")

        if email and password:
            # Django's ModelBackend returns None for unknown email, wrong password,
            # or is_active=False — avoiding account enumeration.
            self.user_cache = authenticate(
                self.request,
                username=email,
                password=password,
            )
            if self.user_cache is None:
                raise forms.ValidationError(
                    "Невірна електронна пошта або пароль.",
                    code="invalid_login",
                )
        return cleaned_data

    def get_user(self) -> User | None:
        return self.user_cache


class RegistrationForm(forms.Form):
    """Multi-role registration form (client, partner, courier)."""

    role = forms.ChoiceField(
        label="Роль",
        choices=PUBLIC_REGISTRATION_ROLES,
        initial=UserRole.CLIENT,
        widget=forms.RadioSelect(attrs={"class": "btn-check"}),
    )
    email = forms.EmailField(
        label="Електронна пошта",
        max_length=254,
        widget=forms.EmailInput(
            attrs={
                "class": "form-control",
                "placeholder": "name@example.com",
                "autocomplete": "email",
                "required": True,
            }
        ),
    )
    full_name = forms.CharField(
        label="Повне ім'я",
        max_length=150,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "placeholder": "Іван Петренко",
                "autocomplete": "name",
                "required": True,
            }
        ),
    )
    phone = forms.CharField(
        label="Номер телефону",
        max_length=13,
        required=False,
        help_text="Формат: +380XXXXXXXXX (обов'язково для кур'єра).",
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "placeholder": "+380501234567",
                "pattern": r"^\+380[0-9]{9}$",
                "title": "Формат: +380XXXXXXXXX",
                "autocomplete": "tel",
            }
        ),
    )
    transport_type = forms.ChoiceField(
        label="Тип транспорту",
        choices=[("", "Оберіть тип транспорту"), *CourierTransportType.choices],
        required=False,
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    # Partner venue registration fields (Stage 2 integration)
    venue_name = forms.CharField(
        label="Назва закладу",
        max_length=150,
        required=False,
        widget=forms.TextInput(
            attrs={"class": "form-control", "placeholder": "Піцерія Неаполь"}
        ),
    )
    venue_category = forms.ModelChoiceField(
        label="Категорія закладу",
        queryset=VenueCategory.objects.none(),
        required=False,
        empty_label="Оберіть категорію",
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    venue_description = forms.CharField(
        label="Опис закладу",
        required=False,
        widget=forms.Textarea(
            attrs={
                "class": "form-control",
                "rows": 2,
                "placeholder": "Короткий опис кухні або асортименту",
            }
        ),
    )
    venue_phone = forms.CharField(
        label="Контактний телефон закладу",
        max_length=13,
        required=False,
        help_text="Формат: +380XXXXXXXXX",
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "placeholder": "+380501234567",
                "pattern": r"^\+380[0-9]{9}$",
            }
        ),
    )
    venue_logo = forms.ImageField(
        label="Логотип закладу",
        required=False,
        validators=[validate_image_file],
        help_text="Формат JPEG або PNG, до 2 МБ.",
        widget=forms.FileInput(
            attrs={"class": "form-control", "accept": "image/jpeg,image/png"}
        ),
    )
    venue_address_text = forms.CharField(
        label="Адреса закладу",
        max_length=255,
        required=False,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "placeholder": "м. Київ, вул. Хрещатик, 1",
            }
        ),
    )
    venue_latitude = forms.DecimalField(
        label="Широта закладу",
        max_digits=9,
        decimal_places=6,
        required=False,
        widget=forms.HiddenInput(),
    )
    venue_longitude = forms.DecimalField(
        label="Довгота закладу",
        max_digits=9,
        decimal_places=6,
        required=False,
        widget=forms.HiddenInput(),
    )
    password1 = forms.CharField(
        label="Пароль",
        min_length=8,
        strip=False,
        help_text="Мінімум 8 символів.",
        widget=forms.PasswordInput(
            attrs={
                "class": "form-control",
                "minlength": "8",
                "autocomplete": "new-password",
                "required": True,
            }
        ),
        error_messages={
            "min_length": "Пароль повинен містити щонайменше 8 символів.",
        },
    )
    password2 = forms.CharField(
        label="Підтвердження пароля",
        strip=False,
        widget=forms.PasswordInput(
            attrs={
                "class": "form-control",
                "minlength": "8",
                "autocomplete": "new-password",
                "required": True,
            }
        ),
    )
    accept_terms = forms.BooleanField(
        label="Я погоджуюся з умовами використання сервісу SmartDelivery",
        required=True,
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
        error_messages={
            "required": "Необхідно підтвердити згоду з умовами використання.",
        },
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        active_qs = VenueCategory.objects.filter(is_active=True).order_by("sort_order", "name")
        self.fields["venue_category"].queryset = active_qs
        self.has_active_venue_categories = active_qs.exists()

    def clean_email(self) -> str:
        email = User.objects.normalize_email(self.cleaned_data.get("email", ""))
        if User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError(
                "Користувач із такою електронною поштою вже зареєстрований."
            )
        return email

    def clean_full_name(self) -> str:
        name = (self.cleaned_data.get("full_name") or "").strip()
        if not name:
            raise forms.ValidationError("Вкажіть повне ім'я.")
        return name

    def clean_phone(self) -> str:
        phone = (self.cleaned_data.get("phone") or "").strip()
        if phone:
            validate_ua_phone(phone)
        return phone

    def clean_venue_phone(self) -> str:
        phone = (self.cleaned_data.get("venue_phone") or "").strip()
        if phone:
            validate_ua_phone(phone)
        return phone

    def _partner_submitted_venue_fields(self, cleaned_data: dict) -> bool:
        return any(
            cleaned_data.get(field) not in (None, "")
            for field in (
                "venue_name",
                "venue_category",
                "venue_description",
                "venue_phone",
                "venue_logo",
                "venue_address_text",
                "venue_latitude",
                "venue_longitude",
            )
        )

    def get_venue_data(self) -> dict | None:
        if not self.is_valid() or self.cleaned_data.get("role") != UserRole.PARTNER:
            return None
        if not self.has_active_venue_categories and not self._partner_submitted_venue_fields(
            self.cleaned_data
        ):
            return None
        return {
            "name": (self.cleaned_data.get("venue_name") or "").strip(),
            "category": self.cleaned_data.get("venue_category"),
            "description": (self.cleaned_data.get("venue_description") or "").strip(),
            "phone": (self.cleaned_data.get("venue_phone") or "").strip(),
            "logo": self.cleaned_data.get("venue_logo"),
            "address_text": (self.cleaned_data.get("venue_address_text") or "").strip(),
            "latitude": self.cleaned_data.get("venue_latitude"),
            "longitude": self.cleaned_data.get("venue_longitude"),
        }

    def clean(self):
        cleaned_data = super().clean()
        role = cleaned_data.get("role")
        phone = cleaned_data.get("phone", "")
        transport_type = cleaned_data.get("transport_type", "")
        password1 = cleaned_data.get("password1")
        password2 = cleaned_data.get("password2")

        if role == UserRole.COURIER:
            if not phone:
                self.add_error(
                    "phone",
                    "Для реєстрації кур'єра номер телефону є обов'язковим.",
                )
            if not transport_type:
                self.add_error(
                    "transport_type",
                    "Оберіть тип транспорту для кур'єра.",
                )

        if role == UserRole.PARTNER and (
            self.has_active_venue_categories or self._partner_submitted_venue_fields(cleaned_data)
        ):
            if not (cleaned_data.get("venue_name") or "").strip():
                self.add_error("venue_name", "Вкажіть назву закладу.")
            if cleaned_data.get("venue_category") is None:
                self.add_error("venue_category", "Оберіть категорію закладу.")
            if not (cleaned_data.get("venue_phone") or "").strip():
                self.add_error("venue_phone", "Вкажіть контактний телефон закладу.")
            if not (cleaned_data.get("venue_address_text") or "").strip():
                self.add_error("venue_address_text", "Вкажіть адресу закладу.")

            lat = cleaned_data.get("venue_latitude")
            lng = cleaned_data.get("venue_longitude")
            if lat is None or lng is None:
                self.add_error(
                    "venue_address_text",
                    "Позначте розташування закладу на карті (координати обов'язкові).",
                )
            else:
                try:
                    validate_coordinates(lat, lng)
                except ValidationFailed as exc:
                    self.add_error("venue_address_text", exc.message)

        if password1:
            candidate = User(
                email=cleaned_data.get("email", ""),
                full_name=cleaned_data.get("full_name", ""),
            )
            try:
                validate_password(password1, user=candidate)
            except DjangoValidationError as exc:
                self.add_error("password1", exc)

        if password1 and password2 and password1 != password2:
            self.add_error("password2", "Паролі не співпадають.")

        return cleaned_data


class ClientProfileForm(forms.Form):
    """Form for editing client personal information and avatar."""

    full_name = forms.CharField(
        label="Повне ім'я",
        max_length=150,
        widget=forms.TextInput(attrs={"class": "form-control", "required": True}),
    )
    email = forms.EmailField(
        label="Електронна пошта",
        max_length=254,
        required=False,
        widget=forms.EmailInput(
            attrs={
                "class": "form-control",
                "placeholder": "name@example.com",
                "autocomplete": "email",
                "required": True,
            }
        ),
    )
    phone = forms.CharField(
        label="Номер телефону",
        max_length=13,
        required=False,
        help_text="Формат: +380XXXXXXXXX",
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "placeholder": "+380501234567",
                "pattern": r"^\+380[0-9]{9}$",
            }
        ),
    )
    avatar = forms.ImageField(
        label="Фото профілю",
        required=False,
        validators=[validate_image_file],
        help_text="Формат JPEG або PNG, розмір до 2 МБ.",
        widget=forms.FileInput(
            attrs={"class": "form-control", "accept": "image/jpeg,image/png"}
        ),
    )
    remove_avatar = forms.BooleanField(
        label="Видалити поточне фото",
        required=False,
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )

    def clean_full_name(self) -> str:
        name = (self.cleaned_data.get("full_name") or "").strip()
        if not name:
            raise forms.ValidationError("Вкажіть повне ім'я.")
        return name

    def clean_phone(self) -> str:
        phone = (self.cleaned_data.get("phone") or "").strip()
        if phone:
            validate_ua_phone(phone)
        return phone


class ClientDeliveryAddressForm(forms.Form):
    """Form for updating client's saved delivery address and coordinates."""

    delivery_address_text = forms.CharField(
        label="Адреса доставки (вулиця, будинок)",
        max_length=255,
        required=False,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "placeholder": "м. Київ, вул. Хрещатик, 1",
            }
        ),
    )
    delivery_entrance = forms.CharField(
        label="Під'їзд",
        max_length=16,
        required=False,
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "Напр. 2"}),
    )
    delivery_floor = forms.CharField(
        label="Поверх",
        max_length=16,
        required=False,
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "Напр. 5"}),
    )
    delivery_apartment = forms.CharField(
        label="Квартира / офіс",
        max_length=32,
        required=False,
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "Напр. 42"}),
    )
    delivery_intercom = forms.CharField(
        label="Домофон / код воріт",
        max_length=32,
        required=False,
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "Напр. 42К"}),
    )
    courier_notes = forms.CharField(
        label="Орієнтир / коментар для кур'єра",
        max_length=255,
        required=False,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "placeholder": "Вхід із двору, зателефонувати біля воріт",
            }
        ),
    )
    delivery_lat = forms.DecimalField(
        label="Широта (WGS 84)",
        max_digits=9,
        decimal_places=6,
        required=False,
        widget=forms.NumberInput(
            attrs={
                "class": "form-control",
                "step": "0.000001",
                "min": "-90",
                "max": "90",
                "placeholder": "50.450100",
            }
        ),
    )
    delivery_lng = forms.DecimalField(
        label="Довгота (WGS 84)",
        max_digits=9,
        decimal_places=6,
        required=False,
        widget=forms.NumberInput(
            attrs={
                "class": "form-control",
                "step": "0.000001",
                "min": "-180",
                "max": "180",
                "placeholder": "30.523400",
            }
        ),
    )

    def clean(self):
        cleaned_data = super().clean()
        lat = cleaned_data.get("delivery_lat")
        lng = cleaned_data.get("delivery_lng")

        if (lat is None) != (lng is None):
            raise forms.ValidationError(
                "Необхідно вказати обидві координати (широту та довготу) або залишити обидва поля порожніми."
            )
        if lat is not None and lng is not None:
            try:
                validate_coordinates(lat, lng)
            except ValidationFailed as exc:
                raise forms.ValidationError(exc.message) from exc
        return cleaned_data


class CourierProfileForm(forms.Form):
    """Form for editing courier personal information, transport type, and avatar."""

    full_name = forms.CharField(
        label="Повне ім'я",
        max_length=150,
        widget=forms.TextInput(attrs={"class": "form-control", "required": True}),
    )
    email = forms.EmailField(
        label="Електронна пошта",
        max_length=254,
        required=False,
        widget=forms.EmailInput(
            attrs={
                "class": "form-control",
                "placeholder": "name@example.com",
                "autocomplete": "email",
                "required": True,
            }
        ),
    )
    phone = forms.CharField(
        label="Номер телефону",
        max_length=13,
        required=True,
        help_text="Формат: +380XXXXXXXXX",
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "placeholder": "+380501234567",
                "pattern": r"^\+380[0-9]{9}$",
                "required": True,
            }
        ),
    )
    transport_type = forms.ChoiceField(
        label="Тип транспорту",
        choices=CourierTransportType.choices,
        widget=forms.Select(attrs={"class": "form-select", "required": True}),
    )
    avatar = forms.ImageField(
        label="Фото профілю",
        required=False,
        validators=[validate_image_file],
        help_text="Формат JPEG або PNG, розмір до 2 МБ.",
        widget=forms.FileInput(
            attrs={"class": "form-control", "accept": "image/jpeg,image/png"}
        ),
    )
    remove_avatar = forms.BooleanField(
        label="Видалити поточне фото",
        required=False,
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )
    payout_details = forms.CharField(
        label="Реквізити для виплат (IBAN або номер картки)",
        max_length=120,
        required=False,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "placeholder": "UA213223130000026007233566001 або 4149 ....",
            }
        ),
    )

    def clean_full_name(self) -> str:
        name = (self.cleaned_data.get("full_name") or "").strip()
        if not name:
            raise forms.ValidationError("Вкажіть повне ім'я.")
        return name

    def clean_phone(self) -> str:
        phone = (self.cleaned_data.get("phone") or "").strip()
        validate_ua_phone(phone)
        return phone


class AdminUserCreationForm(forms.ModelForm):
    """Admin form for creating custom User records (email-based, no username)."""

    password1 = forms.CharField(
        label="Пароль",
        strip=False,
        widget=forms.PasswordInput,
    )
    password2 = forms.CharField(
        label="Підтвердження пароля",
        strip=False,
        widget=forms.PasswordInput,
    )

    class Meta:
        model = User
        fields = ("email", "full_name", "phone", "role", "is_staff", "is_superuser")

    def clean_email(self) -> str:
        email = User.objects.normalize_email(self.cleaned_data.get("email", ""))
        if User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError("Користувач із такою поштою вже існує.")
        return email

    def clean(self):
        cleaned_data = super().clean()
        password1 = cleaned_data.get("password1")
        password2 = cleaned_data.get("password2")
        if password1 and password2 and password1 != password2:
            self.add_error("password2", "Паролі не співпадають.")
        if password1:
            try:
                validate_password(password1, user=self.instance)
            except DjangoValidationError as exc:
                self.add_error("password1", exc)

        role = cleaned_data.get("role")
        phone = (cleaned_data.get("phone") or "").strip()
        cleaned_data["phone"] = phone
        if role == UserRole.COURIER and not phone:
            self.add_error(
                "phone",
                "Для кур'єра номер телефону у форматі +380XXXXXXXXX є обов'язковим.",
            )
        is_staff = cleaned_data.get("is_staff")
        is_superuser = cleaned_data.get("is_superuser")
        if (is_staff or is_superuser) and role != UserRole.ADMIN:
            self.add_error(
                "is_staff" if is_staff else "is_superuser",
                "Доступ до адмінки дозволений лише користувачам із роллю 'Адміністратор'.",
            )
        return cleaned_data

    def save(self, commit: bool = True) -> User:
        user: User = super().save(commit=False)
        user.email = User.objects.normalize_email(user.email)
        user.set_password(self.cleaned_data["password1"])
        if user.role in {UserRole.CLIENT, UserRole.ADMIN}:
            user.is_verified = True
            user.verified_at = timezone.now()
        else:
            user.is_verified = False
            user.verified_at = None
        if commit:
            from accounts.models import ClientProfile, CourierProfile

            user.save()
            if user.role == UserRole.CLIENT:
                ClientProfile.objects.get_or_create(user=user)
            elif user.role == UserRole.COURIER:
                CourierProfile.objects.get_or_create(user=user)
        return user


class AdminUserChangeForm(forms.ModelForm):
    """Admin form for editing User without allowing direct edits to is_verified/verified_at."""

    password = ReadOnlyPasswordHashField(
        label="Пароль",
        help_text=(
            "Паролі зберігаються у хешованому вигляді. "
            'Ви можете змінити пароль за <a href="../password/">цим посиланням</a>.'
        ),
    )

    class Meta:
        model = User
        fields = (
            "email",
            "password",
            "full_name",
            "phone",
            "avatar",
            "role",
            "is_active",
            "is_staff",
            "is_superuser",
            "groups",
            "user_permissions",
        )

    def clean_email(self) -> str:
        email = User.objects.normalize_email(self.cleaned_data.get("email", ""))
        qs = User.objects.filter(email__iexact=email)
        if self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise forms.ValidationError("Користувач із такою поштою вже існує.")
        return email

    def clean(self):
        cleaned_data = super().clean()
        role = cleaned_data.get("role") or getattr(self.instance, "role", None)
        is_staff = cleaned_data.get("is_staff")
        is_superuser = cleaned_data.get("is_superuser")
        if (is_staff or is_superuser) and role != UserRole.ADMIN:
            self.add_error(
                "is_staff" if is_staff else "is_superuser",
                "Доступ до адмінки дозволений лише користувачам із роллю 'Адміністратор'.",
            )
        return cleaned_data
