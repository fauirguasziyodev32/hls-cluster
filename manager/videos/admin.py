from django.contrib import admin, messages
from django.urls import reverse
from django.utils.html import format_html

from . import pa, services
from .models import Account, Video


@admin.register(Account)
class AccountAdmin(admin.ModelAdmin):
    list_display = ["username", "region", "enabled", "quota_mb", "used_mb", "last_status"]
    list_editable = ["enabled", "quota_mb"]
    actions = ["deploy", "update", "check_health"]

    @admin.display(description="Band (MB)")
    def used_mb(self, obj):
        return f"{obj.used_bytes() / 1024 / 1024:.1f}"

    @admin.action(description="Flask node'ni o'rnatish (web app + WSGI)")
    def deploy(self, request, queryset):
        for account in queryset:
            try:
                pa.deploy_node(account)
                account.last_status = "deploy OK"
            except Exception as exc:
                account.last_status = f"deploy xato: {exc}"[:255]
                self.message_user(request, account.last_status, messages.ERROR)
            account.save(update_fields=["last_status"])

    @admin.action(description="Kodni yangilash (git pull + reload)")
    def update(self, request, queryset):
        for account in queryset:
            try:
                account.last_status = f"update OK: {pa.update_node(account)}"[:255]
            except Exception as exc:
                account.last_status = f"update xato: {exc}"[:255]
                self.message_user(request, account.last_status, messages.ERROR)
            account.save(update_fields=["last_status"])

    @admin.action(description="Node ishlayaptimi tekshirish (/health)")
    def check_health(self, request, queryset):
        for account in queryset:
            try:
                info = pa.check_node(account)
                account.last_status = (
                    f"OK: {info['videos']} video, {info['used_bytes'] / 1024 / 1024:.1f} MB, "
                    f"versiya {info.get('version', '?')}"
                )
            except Exception as exc:
                account.last_status = f"ishlamayapti: {exc}"[:255]
            account.save(update_fields=["last_status"])


@admin.register(Video)
class VideoAdmin(admin.ModelAdmin):
    list_display = ["title", "status", "progress", "watch", "short_log", "created_at"]
    readonly_fields = ["uid", "status", "log"]
    actions = ["process", "remove"]

    @admin.display(description="Ko'rish")
    def watch(self, obj):
        if obj.status != "ready":
            return "-"
        return format_html('<a href="{}" target="_blank">ochish</a>', reverse("watch", args=[obj.uid]))

    @admin.display(description="Xato")
    def short_log(self, obj):
        return obj.log[:120]

    @admin.action(description="Bo'lish va akkauntlarga yuklash")
    def process(self, request, queryset):
        for video in queryset.exclude(status="processing"):
            services.process_in_background(video.pk)
        self.message_user(request, "Jarayon fonda boshlandi. Holatni ko'rish uchun sahifani yangilang.")

    @admin.action(description="Nodelardan o'chirish (joyni bo'shatish)")
    def remove(self, request, queryset):
        for video in queryset.exclude(status="processing"):
            try:
                services.remove_from_nodes(video)
            except Exception as exc:
                self.message_user(request, f"{video}: {exc}", messages.ERROR)

    def delete_queryset(self, request, queryset):
        for video in queryset:
            self.delete_model(request, video)

    def delete_model(self, request, obj):
        # Avval nodelardagi fayllar o'chadi, aks holda ular egasiz qolib joy egallaydi.
        services.remove_from_nodes(obj)
        super().delete_model(request, obj)
