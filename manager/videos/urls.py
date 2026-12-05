from django.urls import path

from . import api, mobile_api, site_pages, views

urlpatterns = [
    path("api/v2/session/", mobile_api.api_session, name="mobile-session"),
    path("app/", site_pages.home, name="site-home"),
    path("privacy/", site_pages.privacy, name="site-privacy"),
    path("terms/", site_pages.terms, name="site-terms"),
    path("api/v2/profile/", mobile_api.api_profile, name="mobile-profile"),
    path("api/v2/auth/social/", mobile_api.api_social_login, name="mobile-social-login"),
    path("api/v2/profile/avatar/", mobile_api.api_profile_avatar, name="mobile-profile-avatar"),
    path("api/v2/users/<uuid:user_id>/avatar/", mobile_api.api_user_avatar, name="mobile-user-avatar"),
    path("api/v2/users/<uuid:user_id>/", mobile_api.api_channel, name="mobile-channel"),
    path("api/v2/users/<uuid:user_id>/follow/", mobile_api.api_channel_follow, name="mobile-channel-follow"),
    path("api/v2/following/", mobile_api.api_following, name="mobile-following"),
    path(
        "api/v2/profile/email/send/",
        mobile_api.api_email_verification_send,
        name="mobile-email-send",
    ),
    path(
        "api/v2/profile/email/verify/",
        mobile_api.api_email_verification_confirm,
        name="mobile-email-verify",
    ),
    path("api/v2/feed/", mobile_api.api_feed, name="mobile-feed"),
    path("api/v2/history/", mobile_api.api_watch_history, name="mobile-history"),
    path("api/v2/videos/upload/", mobile_api.api_video_upload, name="mobile-video-upload"),
    path(
        "api/v2/videos/<slug:uid>/",
        mobile_api.api_video_detail,
        name="mobile-video-detail",
    ),
    path(
        "api/v2/videos/<slug:uid>/watch/",
        mobile_api.api_video_watch,
        name="mobile-video-watch",
    ),
    path(
        "api/v2/videos/<slug:uid>/like/",
        mobile_api.api_video_like,
        name="mobile-video-like",
    ),
    path(
        "api/v2/videos/<slug:uid>/process/",
        mobile_api.api_video_process,
        name="mobile-video-process",
    ),
    path(
        "api/v2/videos/<slug:uid>/thumbnail/",
        mobile_api.api_video_thumbnail,
        name="mobile-video-thumbnail",
    ),
    path("api/v1/videos/", api.api_videos, name="api-videos"),
    path("api/v1/videos/presign/", api.api_video_presign, name="api-video-presign"),
    path("api/v1/videos/<slug:uid>/", api.api_video_detail, name="api-video-detail"),
    path("api/v1/videos/<slug:uid>/process/", api.api_video_process, name="api-video-process"),
    path("api/v1/videos/<slug:uid>/thumbnail/", api.api_video_thumbnail, name="api-video-thumbnail"),
    path("watch/<slug:uid>/", views.watch, name="watch"),
    path("v/<slug:uid>/index.m3u8", views.playlist, name="playlist"),
    path("api/accounts/<int:pk>/reload/", views.reload_account_api, name="api-account-reload"),
    path("api/autoreload/due/", views.reload_due_accounts_api, name="api-autoreload-due"),
    path("telegram/webhook/", views.telegram_webhook, name="telegram-webhook"),
]
