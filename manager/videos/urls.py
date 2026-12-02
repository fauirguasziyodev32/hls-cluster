from django.urls import path

from . import views

urlpatterns = [
    path("watch/<slug:uid>/", views.watch, name="watch"),
    path("v/<slug:uid>/index.m3u8", views.playlist, name="playlist"),
]
