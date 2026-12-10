from django.conf import settings
from django.contrib import admin
from django.urls import include, path
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView

from core.views import HealthView, ReadyView

urlpatterns = [
    path("healthz", HealthView.as_view(), name="healthz"),
    path("readyz", ReadyView.as_view(), name="readyz"),
    path("admin/", admin.site.urls),
    path("api/v1/", include("accounts.urls")),
    path("api/v1/", include("protocol.urls")),
    path("api/v1/", include("daily_os.urls")),
    path("api/v1/", include("character.urls")),
    path("api/v1/", include("mentor.urls")),
    path("api/v1/", include("knowledge.urls")),
    path("api/v1/", include("legacy.urls")),
    path("api/v1/", include("personality.urls")),
    path("api/v1/", include("calendars.urls")),
    path("api/v1/", include("dashboard.urls")),
    path("api/v1/", include("goals.urls")),
]

if settings.DEBUG:
    urlpatterns += [
        path("api/schema/", SpectacularAPIView.as_view(), name="schema"),
        path("api/docs/", SpectacularSwaggerView.as_view(url_name="schema")),
    ]
