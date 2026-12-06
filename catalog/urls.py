"""URL routes for public catalog, venue detail, and partner catalog/menu management."""

from django.urls import path

from catalog import views

app_name = "catalog"

urlpatterns = [
    path("", views.catalog_home_view, name="home"),
    path("address/", views.save_delivery_address_view, name="save_delivery_address"),
    path("venues/<int:venue_id>/", views.venue_detail_view, name="venue_detail"),
    # Partner workspace (venue profile, working hours, menu & stop-list)
    path("partner/profile/", views.partner_profile_view, name="partner_profile"),
    path("partner/schedule/", views.partner_schedule_view, name="partner_schedule"),
    path(
        "partner/schedule/toggle-accepting/",
        views.partner_toggle_accepting_view,
        name="partner_toggle_accepting",
    ),
    path("partner/menu/", views.partner_menu_view, name="partner_menu"),
    path(
        "partner/menu/sections/create/",
        views.partner_section_create_view,
        name="partner_section_create",
    ),
    path(
        "partner/menu/sections/<int:section_id>/edit/",
        views.partner_section_edit_view,
        name="partner_section_edit",
    ),
    path(
        "partner/menu/sections/<int:section_id>/delete/",
        views.partner_section_delete_view,
        name="partner_section_delete",
    ),
    path(
        "partner/menu/items/create/",
        views.partner_item_create_view,
        name="partner_item_create",
    ),
    path(
        "partner/menu/items/<int:item_id>/edit/",
        views.partner_item_edit_view,
        name="partner_item_edit",
    ),
    path(
        "partner/menu/items/<int:item_id>/delete/",
        views.partner_item_delete_view,
        name="partner_item_delete",
    ),
    path(
        "partner/menu/items/<int:item_id>/toggle-availability/",
        views.partner_item_toggle_availability_view,
        name="partner_item_toggle_availability",
    ),
    path(
        "partner/menu/items/<int:item_id>/modifier-groups/create/",
        views.partner_modgroup_create_view,
        name="partner_modgroup_create",
    ),
    path(
        "partner/menu/modifier-groups/<int:group_id>/edit/",
        views.partner_modgroup_edit_view,
        name="partner_modgroup_edit",
    ),
    path(
        "partner/menu/modifier-groups/<int:group_id>/delete/",
        views.partner_modgroup_delete_view,
        name="partner_modgroup_delete",
    ),
    path(
        "partner/menu/modifier-groups/<int:group_id>/modifiers/create/",
        views.partner_modifier_create_view,
        name="partner_modifier_create",
    ),
    path(
        "partner/menu/modifiers/<int:modifier_id>/edit/",
        views.partner_modifier_edit_view,
        name="partner_modifier_edit",
    ),
    path(
        "partner/menu/modifiers/<int:modifier_id>/delete/",
        views.partner_modifier_delete_view,
        name="partner_modifier_delete",
    ),
    path(
        "partner/menu/modifiers/<int:modifier_id>/toggle-availability/",
        views.partner_modifier_toggle_availability_view,
        name="partner_modifier_toggle_availability",
    ),
]
