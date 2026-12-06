"""URL configuration for SmartDelivery project."""

from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path

from catalog.views import catalog_home_view

urlpatterns = [
    path("", catalog_home_view, name="home"),
    path("", include("core.urls")),
    path("", include("catalog.urls")),
    path("", include("orders.urls")),
    path("", include("finance.urls")),
    path("courier/", include("courier.urls")),
    path("accounts/", include("accounts.urls")),
    path("admin/", admin.site.urls),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)

handler403 = "core.views.error_403"
handler404 = "core.views.error_404"
handler500 = "core.views.error_500"
