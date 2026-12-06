"""URL routes for core internal support ticket center."""

from django.urls import path

from core import views

app_name = "core"

urlpatterns = [
    path("support/", views.support_tickets_view, name="support_list"),
    path("geo/reverse/", views.geo_reverse_view, name="geo_reverse"),
    path("geo/search/", views.geo_search_view, name="geo_search"),
]
