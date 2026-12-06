"""URL routes for authentication, registration, verification, and profiles."""

from django.urls import path

from accounts import views

app_name = "accounts"

urlpatterns = [
    path("login/", views.login_view, name="login"),
    path("logout/", views.logout_view, name="logout"),
    path("register/", views.register_view, name="register"),
    path(
        "pending-verification/",
        views.pending_verification_view,
        name="pending_verification",
    ),
    path("profile/", views.client_profile_view, name="client_profile"),
    path(
        "profile/address/",
        views.client_delivery_address_view,
        name="client_delivery_address",
    ),
    path("courier/profile/", views.courier_profile_view, name="courier_profile"),
    path(
        "partner/account/",
        views.partner_account_profile_view,
        name="partner_account_profile",
    ),
    path("password-change/", views.password_change_view, name="password_change"),
    path("partner/", views.partner_dashboard_stub_view, name="partner_dashboard_stub"),
    path("courier/", views.courier_dashboard_stub_view, name="courier_dashboard_stub"),
]
