from django.urls import path

from . import views

urlpatterns = [
    path("watch/<slug:uid>/", views.watch, name="watch"),
    path("v/<slug:uid>/index.m3u8", views.playlist, name="playlist"),
    path("api/accounts/<int:pk>/reload/", views.reload_account_api, name="api-account-reload"),
    path("api/autoreload/due/", views.reload_due_accounts_api, name="api-autoreload-due"),
    path("telegram/webhook/", views.telegram_webhook, name="telegram-webhook"),
]
