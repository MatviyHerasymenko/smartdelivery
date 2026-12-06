"""Views for authentication, registration, verification wait screen, and user profiles."""

from __future__ import annotations

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordChangeForm
from django.core.exceptions import PermissionDenied
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import NoReverseMatch, reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from accounts.forms import (
    ClientDeliveryAddressForm,
    ClientProfileForm,
    CourierProfileForm,
    LoginForm,
    RegistrationForm,
)
from accounts.models import ClientProfile, CourierProfile, User, UserRole
from accounts.services import (
    register_client,
    register_courier,
    register_partner,
    update_client_delivery_address,
    update_client_profile,
    update_courier_profile,
    update_partner_account_profile,
)
from core.exceptions import DomainError
from core.http import is_ajax_request, json_ok
from core.permissions import role_required, verified_required
from finance.models import DebtStatus
from finance.selectors import get_client_debts, get_client_open_debt_total
from orders.guest_cart import merge_guest_cart_into_user_cart
from orders.review_selectors import get_courier_rating_summary, get_courier_reviews


def _reverse_first(*url_names: str, fallback: str = "/") -> str:
    """Resolve the first available named URL (allows seamless handoff in Stages 2-5)."""
    for name in url_names:
        try:
            return reverse(name)
        except NoReverseMatch:
            continue
    return fallback


def get_post_login_redirect_url(user: User) -> str:
    """Return the default landing URL according to the user's role and verification."""
    if user.role == UserRole.ADMIN or user.is_staff:
        return "/admin/"

    if user.role == UserRole.PARTNER:
        if not user.is_verified:
            return reverse("accounts:pending_verification")
        return _reverse_first(
            "orders:partner_dashboard",
            "accounts:partner_dashboard_stub",
        )

    if user.role == UserRole.COURIER:
        if not user.is_verified:
            return reverse("accounts:pending_verification")
        return _reverse_first(
            "courier:queue",
            "accounts:courier_dashboard_stub",
        )

    return _reverse_first("catalog:home", "home")


def login_view(request: HttpRequest) -> HttpResponse:
    """Authenticate user by email and password and redirect by role."""
    if request.user.is_authenticated:
        return redirect(get_post_login_redirect_url(request.user))

    next_url = request.POST.get("next") or request.GET.get("next") or ""

    if request.method == "POST":
        form = LoginForm(request=request, data=request.POST)
        if form.is_valid():
            user = form.get_user()
            assert user is not None
            login(request, user)
            merged_lines = merge_guest_cart_into_user_cart(request.session, user)
            if merged_lines:
                messages.success(
                    request,
                    f"Вітаємо, {user.full_name}! Позиції з гостьового кошика ({merged_lines}) збережено.",
                )
            else:
                messages.success(request, f"Вітаємо, {user.full_name}!")

            if (
                next_url
                and user.is_verified
                and url_has_allowed_host_and_scheme(
                    url=next_url,
                    allowed_hosts={request.get_host()},
                    require_https=request.is_secure(),
                )
            ):
                return redirect(next_url)
            return redirect(get_post_login_redirect_url(user))
    else:
        form = LoginForm(request=request)

    return render(
        request,
        "accounts/login.html",
        {"form": form, "next": next_url},
    )


@require_POST
def logout_view(request: HttpRequest) -> HttpResponse:
    """Log out the current user (POST only for CSRF safety)."""
    logout(request)
    messages.info(request, "Ви вийшли з облікового запису.")
    return redirect(settings.LOGOUT_REDIRECT_URL)


def register_view(request: HttpRequest) -> HttpResponse:
    """Register a client, partner, or courier account via accounts.services."""
    if request.user.is_authenticated:
        return redirect(get_post_login_redirect_url(request.user))

    if request.method == "POST":
        form = RegistrationForm(request.POST, request.FILES)
        if form.is_valid():
            role = form.cleaned_data["role"]
            try:
                if role == UserRole.CLIENT:
                    user = register_client(
                        email=form.cleaned_data["email"],
                        password=form.cleaned_data["password1"],
                        full_name=form.cleaned_data["full_name"],
                        phone=form.cleaned_data.get("phone", ""),
                    )
                    success_msg = "Реєстрацію успішно завершено!"
                elif role == UserRole.PARTNER:
                    user = register_partner(
                        email=form.cleaned_data["email"],
                        password=form.cleaned_data["password1"],
                        full_name=form.cleaned_data["full_name"],
                        phone=form.cleaned_data.get("phone", ""),
                        venue_data=form.get_venue_data(),
                    )
                    success_msg = (
                        "Обліковий запис партнера створено. "
                        "Доступ до робочої панелі відкриється після верифікації адміністратором."
                    )
                else:
                    user = register_courier(
                        email=form.cleaned_data["email"],
                        password=form.cleaned_data["password1"],
                        full_name=form.cleaned_data["full_name"],
                        phone=form.cleaned_data["phone"],
                        transport_type=form.cleaned_data["transport_type"],
                    )
                    success_msg = (
                        "Обліковий запис кур'єра створено. "
                        "Доступ до черги замовлень відкриється після верифікації адміністратором."
                    )
            except DomainError as exc:
                form.add_error(None, exc.message)
            else:
                login(request, user)
                merged_lines = merge_guest_cart_into_user_cart(request.session, user)
                if merged_lines:
                    messages.success(
                        request,
                        f"{success_msg} Позиції з кошика ({merged_lines}) автоматично перенесено.",
                    )
                    return redirect("orders:cart")
                messages.success(request, success_msg)
                return redirect(get_post_login_redirect_url(user))
    else:
        initial_role = request.GET.get("role", UserRole.CLIENT)
        if initial_role not in {UserRole.CLIENT, UserRole.PARTNER, UserRole.COURIER}:
            initial_role = UserRole.CLIENT
        form = RegistrationForm(initial={"role": initial_role})

    return render(request, "accounts/register.html", {"form": form})


@login_required
def pending_verification_view(request: HttpRequest) -> HttpResponse:
    """Waiting page for unverified partners and couriers."""
    if not request.user.is_active:
        raise PermissionDenied("Обліковий запис деактивовано.")
    if request.user.is_verified:
        return redirect(get_post_login_redirect_url(request.user))
    return render(request, "accounts/pending_verification.html")


@role_required(UserRole.CLIENT)
def client_profile_view(request: HttpRequest) -> HttpResponse:
    """View and edit client profile and saved delivery address."""
    profile, _ = ClientProfile.objects.get_or_create(user=request.user)

    if request.method == "POST":
        profile_form = ClientProfileForm(request.POST, request.FILES)
        if profile_form.is_valid():
            try:
                update_client_profile(
                    request.user,
                    full_name=profile_form.cleaned_data["full_name"],
                    phone=profile_form.cleaned_data.get("phone", ""),
                    email=profile_form.cleaned_data.get("email") or None,
                    avatar=profile_form.cleaned_data.get("avatar"),
                    remove_avatar=profile_form.cleaned_data.get("remove_avatar", False),
                )
            except DomainError as exc:
                profile_form.add_error(None, exc.message)
            else:
                messages.success(request, "Профіль клієнта оновлено.")
                return redirect("accounts:client_profile")
    else:
        profile_form = ClientProfileForm(
            initial={
                "full_name": request.user.full_name,
                "email": request.user.email,
                "phone": request.user.phone,
            }
        )

    address_form = ClientDeliveryAddressForm(
        initial={
            "delivery_address_text": profile.delivery_address_text,
            "delivery_entrance": profile.delivery_entrance,
            "delivery_floor": profile.delivery_floor,
            "delivery_apartment": profile.delivery_apartment,
            "delivery_intercom": profile.delivery_intercom,
            "courier_notes": profile.courier_notes,
            "delivery_lat": profile.delivery_lat,
            "delivery_lng": profile.delivery_lng,
        }
    )

    client_debts = list(get_client_debts(request.user))
    open_debts = [debt for debt in client_debts if debt.status == DebtStatus.OPEN]
    open_debt_total = get_client_open_debt_total(request.user)

    return render(
        request,
        "accounts/client_profile.html",
        {
            "profile": profile,
            "profile_form": profile_form,
            "address_form": address_form,
            "client_debts": client_debts,
            "open_debts": open_debts,
            "open_debt_total": open_debt_total,
        },
    )


@role_required(UserRole.CLIENT)
@require_POST
def client_delivery_address_view(request: HttpRequest) -> HttpResponse:
    """Save client's delivery coordinates and text address."""
    profile, _ = ClientProfile.objects.get_or_create(user=request.user)
    address_form = ClientDeliveryAddressForm(request.POST)

    if address_form.is_valid():
        try:
            saved_profile = update_client_delivery_address(
                request.user,
                delivery_lat=address_form.cleaned_data.get("delivery_lat"),
                delivery_lng=address_form.cleaned_data.get("delivery_lng"),
                delivery_address_text=address_form.cleaned_data.get(
                    "delivery_address_text", ""
                ),
                delivery_entrance=address_form.cleaned_data.get("delivery_entrance", ""),
                delivery_floor=address_form.cleaned_data.get("delivery_floor", ""),
                delivery_apartment=address_form.cleaned_data.get("delivery_apartment", ""),
                delivery_intercom=address_form.cleaned_data.get("delivery_intercom", ""),
                courier_notes=address_form.cleaned_data.get("courier_notes", ""),
            )
        except DomainError as exc:
            address_form.add_error(None, exc.message)
        else:
            # Synchronize catalog session address with profile (A7) so catalog & checkout stay consistent.
            if saved_profile.delivery_lat is not None and saved_profile.delivery_lng is not None:
                request.session["catalog_delivery_lat"] = str(saved_profile.delivery_lat)
                request.session["catalog_delivery_lng"] = str(saved_profile.delivery_lng)
                request.session["catalog_delivery_address_text"] = saved_profile.delivery_address_text
            else:
                request.session.pop("catalog_delivery_lat", None)
                request.session.pop("catalog_delivery_lng", None)
                request.session.pop("catalog_delivery_address_text", None)
            messages.success(request, "Адресу доставки збережено.")
            return redirect("accounts:client_profile")

    profile_form = ClientProfileForm(
        initial={
            "full_name": request.user.full_name,
            "email": request.user.email,
            "phone": request.user.phone,
        }
    )
    client_debts = list(get_client_debts(request.user))
    open_debts = [debt for debt in client_debts if debt.status == DebtStatus.OPEN]
    open_debt_total = get_client_open_debt_total(request.user)
    return render(
        request,
        "accounts/client_profile.html",
        {
            "profile": profile,
            "profile_form": profile_form,
            "address_form": address_form,
            "client_debts": client_debts,
            "open_debts": open_debts,
            "open_debt_total": open_debt_total,
        },
        status=400,
    )


@role_required(UserRole.PARTNER)
@verified_required
@require_POST
def partner_account_profile_view(request: HttpRequest) -> HttpResponse:
    """Update partner's personal User full_name, email & phone (Б5)."""
    full_name = (request.POST.get("full_name") or "").strip()
    phone = (request.POST.get("phone") or "").strip()
    email = (request.POST.get("email") or "").strip() or None
    try:
        update_partner_account_profile(
            request.user,
            full_name=full_name,
            phone=phone,
            email=email,
        )
    except DomainError as exc:
        messages.error(request, exc.message)
    else:
        messages.success(request, "Особисті дані власника закладу оновлено.")
    return redirect("catalog:partner_profile")


@login_required
def password_change_view(request: HttpRequest) -> HttpResponse:
    """Authenticated password change for all roles (Б5)."""
    if not request.user.is_active:
        raise PermissionDenied("Обліковий запис деактивовано.")
    if request.method == "POST":
        form = PasswordChangeForm(request.user, request.POST)
        if form.is_valid():
            user = form.save()
            update_session_auth_hash(request, user)
            messages.success(request, "Пароль успішно змінено!")
            if user.role == UserRole.CLIENT:
                return redirect("accounts:client_profile")
            if user.role == UserRole.COURIER and user.is_verified:
                return redirect("accounts:courier_profile")
            if user.role == UserRole.PARTNER and user.is_verified:
                return redirect("catalog:partner_profile")
            return redirect(get_post_login_redirect_url(user))
    else:
        form = PasswordChangeForm(request.user)

    for field in form.fields.values():
        field.widget.attrs["class"] = "form-control"
    form.fields["old_password"].label = "Поточний пароль"
    form.fields["new_password1"].label = "Новий пароль"
    form.fields["new_password2"].label = "Підтвердження нового пароля"

    return render(
        request,
        "accounts/password_change.html",
        {"form": form},
    )


@role_required(UserRole.COURIER)
@verified_required
def courier_profile_view(request: HttpRequest) -> HttpResponse:
    """View and edit verified courier profile."""
    profile, _ = CourierProfile.objects.get_or_create(
        user=request.user,
        defaults={"transport_type": CourierProfile.TransportType.FOOT},
    )

    if request.method == "POST":
        form = CourierProfileForm(request.POST, request.FILES)
        if form.is_valid():
            try:
                update_courier_profile(
                    request.user,
                    full_name=form.cleaned_data["full_name"],
                    phone=form.cleaned_data["phone"],
                    transport_type=form.cleaned_data["transport_type"],
                    email=form.cleaned_data.get("email") or None,
                    avatar=form.cleaned_data.get("avatar"),
                    remove_avatar=form.cleaned_data.get("remove_avatar", False),
                    payout_details=form.cleaned_data.get("payout_details", ""),
                )
            except DomainError as exc:
                form.add_error(None, exc.message)
            else:
                messages.success(request, "Профіль кур'єра оновлено.")
                return redirect("accounts:courier_profile")
    else:
        form = CourierProfileForm(
            initial={
                "full_name": request.user.full_name,
                "email": request.user.email,
                "phone": request.user.phone,
                "transport_type": profile.transport_type,
                "payout_details": profile.payout_details,
            }
        )

    courier_rating_summary = get_courier_rating_summary(profile, include_distribution=True)
    courier_reviews = get_courier_reviews(profile, limit=10)

    return render(
        request,
        "accounts/courier_profile.html",
        {
            "profile": profile,
            "form": form,
            "courier_rating_summary": courier_rating_summary,
            "courier_reviews": courier_reviews,
        },
    )


@role_required(UserRole.PARTNER)
@verified_required
def partner_dashboard_stub_view(request: HttpRequest) -> HttpResponse:
    """Verified partner workspace overview hub (`/accounts/partner/`)."""
    if is_ajax_request(request):
        return json_ok({"role": UserRole.PARTNER, "verified": True})
    return render(
        request,
        "accounts/workspace_placeholder.html",
        {
            "workspace_title": "Кабінет партнера",
            "workspace_description": (
                "Ваш обліковий запис верифіковано. Оберіть потрібний розділ управління "
                "закладом, замовленнями або фінансовою звітністю."
            ),
        },
    )


@role_required(UserRole.COURIER)
@verified_required
def courier_dashboard_stub_view(request: HttpRequest) -> HttpResponse:
    """Verified courier workspace overview hub (`/accounts/courier/`)."""
    if is_ajax_request(request):
        return json_ok({"role": UserRole.COURIER, "verified": True})
    return render(
        request,
        "accounts/workspace_placeholder.html",
        {
            "workspace_title": "Кабінет кур'єра",
            "workspace_description": (
                "Ваш обліковий запис верифіковано. Перейдіть до черги доступних замовлень, "
                "поточної доставки, фінансів або налаштувань профілю."
            ),
        },
    )
