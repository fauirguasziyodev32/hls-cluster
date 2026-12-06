from django.contrib import admin
from django.http import HttpResponse
from django.urls import include, path
from django.views.generic import RedirectView

from videos import stt_admin

urlpatterns = [
    path("healthz", lambda request: HttpResponse("ok")),
    path("admin/stt-dataset/", include(stt_admin.urlpatterns)),
    path("admin/", admin.site.urls),
    path("", include("videos.urls")),
    path("", RedirectView.as_view(url="/admin/videos/video/")),
]
