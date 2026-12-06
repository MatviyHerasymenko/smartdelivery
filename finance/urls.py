"""URL routes for partner finance, courier finance, and client debt payment."""

from django.urls import path

from finance import views

app_name = "finance"

urlpatterns = [
    path(
        "partner/finance/",
        views.partner_finance_summary_view,
        name="partner_summary",
    ),
    path(
        "partner/finance/request-payout/",
        views.partner_request_payout_view,
        name="partner_request_payout",
    ),
    path(
        "courier/finance/",
        views.courier_finance_summary_view,
        name="courier_summary",
    ),
    path(
        "courier/finance/request/",
        views.courier_request_finance_view,
        name="courier_request_finance",
    ),
    path(
        "finance/requests/<int:request_id>/cancel/",
        views.cancel_finance_request_view,
        name="cancel_finance_request",
    ),
    path(
        "profile/debts/<int:debt_id>/pay/",
        views.client_pay_debt_view,
        name="pay_debt",
    ),
]
