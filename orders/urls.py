"""URL routes for cart, checkout, client order tracking, and partner order dashboard."""

from django.urls import path

from orders import views

app_name = "orders"

urlpatterns = [
    path("cart/", views.cart_detail_view, name="cart"),
    path("cart/add/", views.cart_add_view, name="cart_add"),
    path(
        "cart/items/<int:cart_item_id>/update/",
        views.cart_item_update_view,
        name="cart_item_update",
    ),
    path(
        "cart/items/<int:cart_item_id>/remove/",
        views.cart_item_remove_view,
        name="cart_item_remove",
    ),
    path("cart/clear/", views.cart_clear_view, name="cart_clear"),
    path("checkout/", views.checkout_view, name="checkout"),
    path(
        "checkout/address/",
        views.checkout_update_address_view,
        name="checkout_update_address",
    ),
    # Client order history, tracking, polling, and pre-confirmation cancellation
    path("orders/", views.order_history_view, name="history"),
    path("orders/<int:order_id>/", views.order_detail_view, name="detail"),
    path(
        "orders/<int:order_id>/status/",
        views.order_status_poll_view,
        name="status_poll",
    ),
    path(
        "orders/<int:order_id>/cancel/",
        views.order_cancel_by_client_view,
        name="cancel_by_client",
    ),
    path(
        "orders/<int:order_id>/feedback/",
        views.order_feedback_view,
        name="submit_feedback",
    ),
    path(
        "orders/<int:order_id>/reviews/",
        views.order_review_submit_view,
        name="submit_reviews",
    ),
    path(
        "orders/<int:order_id>/reorder/",
        views.order_reorder_view,
        name="reorder",
    ),
    # Partner order management dashboard, polling, and FSM actions
    path("partner/orders/", views.partner_dashboard_view, name="partner_dashboard"),
    path(
        "partner/orders/history/",
        views.partner_order_history_view,
        name="partner_history",
    ),
    path(
        "partner/orders/poll/",
        views.partner_orders_poll_view,
        name="partner_orders_poll",
    ),
    path(
        "partner/orders/<int:order_id>/confirm/",
        views.partner_order_confirm_view,
        name="partner_order_confirm",
    ),
    path(
        "partner/orders/<int:order_id>/reject/",
        views.partner_order_reject_view,
        name="partner_order_reject",
    ),
    path(
        "partner/orders/<int:order_id>/ready/",
        views.partner_order_ready_view,
        name="partner_order_ready",
    ),
    path(
        "partner/orders/<int:order_id>/cancel/",
        views.partner_order_cancel_view,
        name="partner_order_cancel",
    ),
]
