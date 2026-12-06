"""Role-based access control (RBAC) and verification decorators & CBV mixins."""

from __future__ import annotations

from functools import wraps
from urllib.parse import urlencode

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.urls import NoReverseMatch, reverse

from core.http import is_ajax_request, json_error


def _login_redirect(request: HttpRequest) -> HttpResponse:
    login_url = settings.LOGIN_URL
    query = urlencode({"next": request.get_full_path()})
    return redirect(f"{login_url}?{query}")


def _pending_verification_redirect() -> HttpResponse:
    try:
        url = reverse("accounts:pending_verification")
    except NoReverseMatch:
        url = "/accounts/pending-verification/"
    return redirect(url)


def role_required(*roles: str, json_only: bool = False):
    """Allow access only to authenticated active users having one of ``roles``.

    For HTML requests: redirects anonymous users to login and raises 403 for
    authenticated users with a mismatched role.
    For AJAX/JSON requests (or when ``json_only=True``): returns 401 or 403
    structured JSON.
    """
    allowed = set(roles)

    def decorator(view_func):
        @wraps(view_func)
        def _wrapped(request: HttpRequest, *args, **kwargs):
            user = request.user
            wants_json = json_only or is_ajax_request(request)
            if not user.is_authenticated:
                if wants_json:
                    return json_error(
                        "authentication_required",
                        "Необхідно увійти в обліковий запис.",
                        status=401,
                    )
                return _login_redirect(request)

            if not user.is_active or getattr(user, "role", None) not in allowed:
                if wants_json:
                    return json_error(
                        "forbidden",
                        "Недостатньо прав для виконання цієї дії.",
                        status=403,
                    )
                raise PermissionDenied("Недостатньо прав для перегляду цієї сторінки.")

            return view_func(request, *args, **kwargs)

        return _wrapped

    return decorator


def verified_required(view_func=None, *, json_only: bool = False):
    """Require an authenticated, active, and verified user account.

    Unverified partners/couriers are redirected to the pending-verification
    page for HTML requests or receive a 403 JSON error for AJAX / ``json_only``
    requests.
    """

    def decorator(func):
        @wraps(func)
        def _wrapped(request: HttpRequest, *args, **kwargs):
            user = request.user
            wants_json = json_only or is_ajax_request(request)
            if not user.is_authenticated:
                if wants_json:
                    return json_error(
                        "authentication_required",
                        "Необхідно увійти в обліковий запис.",
                        status=401,
                    )
                return _login_redirect(request)

            if not user.is_active:
                if wants_json:
                    return json_error(
                        "account_inactive",
                        "Обліковий запис деактивовано.",
                        status=403,
                    )
                raise PermissionDenied("Обліковий запис деактивовано.")

            if not getattr(user, "is_verified", False):
                if wants_json:
                    return json_error(
                        "verification_required",
                        "Обліковий запис очікує верифікації адміністратором.",
                        status=403,
                    )
                return _pending_verification_redirect()

            return func(request, *args, **kwargs)

        return _wrapped

    if view_func is not None:
        return decorator(view_func)
    return decorator


class RoleRequiredMixin:
    """Class-based view mixin enforcing role membership and optional verification."""

    allowed_roles: tuple[str, ...] = ()
    require_verified: bool = False

    def dispatch(self, request: HttpRequest, *args, **kwargs):
        user = request.user
        if not user.is_authenticated:
            if is_ajax_request(request):
                return json_error(
                    "authentication_required",
                    "Необхідно увійти в обліковий запис.",
                    status=401,
                )
            return _login_redirect(request)

        if not user.is_active or (
            self.allowed_roles and getattr(user, "role", None) not in self.allowed_roles
        ):
            if is_ajax_request(request):
                return json_error(
                    "forbidden",
                    "Недостатньо прав для виконання цієї дії.",
                    status=403,
                )
            raise PermissionDenied("Недостатньо прав для перегляду цієї сторінки.")

        if self.require_verified and not getattr(user, "is_verified", False):
            if is_ajax_request(request):
                return json_error(
                    "verification_required",
                    "Обліковий запис очікує верифікації адміністратором.",
                    status=403,
                )
            return _pending_verification_redirect()

        return super().dispatch(request, *args, **kwargs)
