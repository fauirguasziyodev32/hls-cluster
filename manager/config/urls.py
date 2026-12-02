from django.contrib import admin
from django.urls import include, path
from django.views.generic import RedirectView

urlpatterns = [
    path("admin/", admin.site.urls),
    path("", include("videos.urls")),
    path("", RedirectView.as_view(url="/admin/videos/video/")),
]
