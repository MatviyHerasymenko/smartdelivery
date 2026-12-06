"""URL routes for courier queue, active delivery tracking, and execution actions."""

from django.urls import path

from courier import views

app_name = "courier"

urlpatterns = [
    path("queue/", views.queue_view, name="queue"),
    path("queue/poll/", views.queue_poll_view, name="queue_poll"),
    path("active/", views.active_order_view, name="active_order"),
    path("active/poll/", views.active_order_poll_view, name="active_order_poll"),
    path("history/", views.history_view, name="history"),
    path("status/", views.toggle_online_view, name="toggle_online"),
    path(
        "orders/<int:order_id>/accept/",
        views.accept_order_view,
        name="accept_order",
    ),
    path(
        "orders/<int:order_id>/refuse/",
        views.refuse_order_view,
        name="refuse_order",
    ),
    path(
        "orders/<int:order_id>/pickup/",
        views.pickup_order_view,
        name="pickup_order",
    ),
    path(
        "orders/<int:order_id>/deliver/",
        views.deliver_order_view,
        name="deliver_order",
    ),
    path(
        "orders/<int:order_id>/fail/",
        views.fail_delivery_view,
        name="fail_delivery",
    ),
]
