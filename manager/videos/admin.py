import json

from django.conf import settings
from django.contrib import admin, messages
from django.db import transaction
from django import forms
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import path, reverse
from django.utils.html import format_html

from . import cronjob_service, notify, pa, pa_provisioner, r2, services, stt_dataset  # noqa: F401 — signallar
from .models import (
    Account,
    SttConsent,
    SttCrowdAction,
    SttSubmission,
    AppUser,
    AutoProvisionSettings,
    AutoReloadJob,
    CatalogTitle,
    Category,
    CronJobAccount,
    NotificationSettings,
    Playlist,
    PlaylistItem,
    ProvisionJob,
    TelegramImport,
    Track,
    Video,
    Worker,
)


class VideoAdminForm(forms.ModelForm):
    class Meta:
        model = Video
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["visibility"].required = False
        self.fields["moderation"].required = False

    def clean_visibility(self):
        return self.cleaned_data.get("visibility") or "public"

    def clean_moderation(self):
        # Admin panelda qo'shilgan video odatda darhol tasdiqlangan bo'ladi.
        return self.cleaned_data.get("moderation") or "approved"


@admin.register(Account)
class AccountAdmin(admin.ModelAdmin):
    list_display = [
        "username",
        "region",
        "enabled",
        "quota_mb",
        "used_mb",
        "reload_interval_days",
        "auto_created",
        "last_reload_at",
        "last_status",
    ]
    list_editable = ["enabled", "quota_mb", "reload_interval_days"]
    actions = [
        "deploy",
        "update",
        "check_health",
        "reload_now",
        "setup_cron_weekly",
        "setup_cron_biweekly",
    ]

    def get_urls(self):
        custom = [
            path(
                "auto-create/",
                self.admin_site.admin_view(self.auto_create_view),
                name="videos_account_auto_create",
            ),
        ]
        return custom + super().get_urls()

    def auto_create_view(self, request):
        if request.method == "POST":
            title = request.POST.get("title", "video")
            count = min(max(int(request.POST.get("count", 1)), 1), 10)
            quota_mb = int(request.POST.get("quota_mb", settings.PA_AUTO_QUOTA_MB))
            password = request.POST.get("password") or settings.PA_DEFAULT_PASSWORD
            interval_days = int(request.POST.get("interval_days", 7))
            setup_cron = request.POST.get("setup_cron") == "on"

            job = pa_provisioner.provision_accounts_in_background(
                title=title,
                count=count,
                quota_mb=quota_mb,
                password=password,
                interval_days=interval_days,
                setup_cron=setup_cron,
            )
            self.message_user(
                request,
                f"{count} ta akkaunt fonda parallel yaratilmoqda (Job #{job.pk}). Sahifani yangilab holatni kuzating.",
                messages.SUCCESS,
            )
            return redirect("admin:videos_provisionjob_changelist")

        context = {
            **self.admin_site.each_context(request),
            "default_quota_mb": settings.PA_AUTO_QUOTA_MB,
            "default_password": settings.PA_DEFAULT_PASSWORD,
        }
        return render(request, "admin/videos/account/auto_create.html", context)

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

    @admin.action(description="Hozir reload qilish")
    def reload_now(self, request, queryset):
        for account in queryset:
            try:
                pa.reload_node(account)
                account.last_status = "reload OK"
            except Exception as exc:
                account.last_status = f"reload xato: {exc}"[:255]
                self.message_user(request, account.last_status, messages.ERROR)
            account.save(update_fields=["last_status"])

    def _setup_cron(self, request, queryset, interval_days):
        for account in queryset:
            try:
                cronjob_service.setup_autoreload_for_account(account, interval_days=interval_days)
                account.last_status = f"CronJob OK ({interval_days} kun)"
            except Exception as exc:
                account.last_status = f"CronJob xato: {exc}"[:255]
                self.message_user(request, account.last_status, messages.ERROR)
            account.save(update_fields=["last_status"])

    @admin.action(description="Cron-job.org avto-reload ulash (har 1 haftada)")
    def setup_cron_weekly(self, request, queryset):
        self._setup_cron(request, queryset, 7)

    @admin.action(description="Cron-job.org avto-reload ulash (har 2 haftada)")
    def setup_cron_biweekly(self, request, queryset):
        self._setup_cron(request, queryset, 14)


@admin.register(CronJobAccount)
class CronJobAccountAdmin(admin.ModelAdmin):
    list_display = ["name", "is_active", "jobs_usage", "max_jobs", "created_at"]
    list_editable = ["is_active", "max_jobs"]

    @admin.display(description="Band joblar")
    def jobs_usage(self, obj):
        return f"{obj.active_jobs_count()} / {obj.max_jobs}"


@admin.register(AutoReloadJob)
class AutoReloadJobAdmin(admin.ModelAdmin):
    list_display = ["account", "cron_account", "interval_days", "job_id", "enabled", "last_synced_at"]
    list_filter = ["interval_days", "enabled", "cron_account"]
    actions = ["sync_jobs", "delete_remote_jobs"]

    @admin.action(description="Cron-job.org bilan qayta sinxronlash")
    def sync_jobs(self, request, queryset):
        for job in queryset.select_related("account"):
            try:
                cronjob_service.setup_autoreload_for_account(job.account, interval_days=job.interval_days)
            except Exception as exc:
                self.message_user(request, f"{job.account.username}: {exc}", messages.ERROR)

    @admin.action(description="Cron-job.org dan o'chirish")
    def delete_remote_jobs(self, request, queryset):
        for job in queryset.select_related("cron_account"):
            try:
                cronjob_service.delete_remote_job(job.cron_account, job.job_id)
                job.enabled = False
                job.job_id = None
                job.save(update_fields=["enabled", "job_id"])
            except Exception as exc:
                self.message_user(request, f"{job}: {exc}", messages.ERROR)


@admin.register(ProvisionJob)
class ProvisionJobAdmin(admin.ModelAdmin):
    list_display = ["id", "title", "progress", "status", "short_log", "created_at"]
    readonly_fields = ["title", "total", "done", "status", "log", "created_at"]

    @admin.display(description="Jarayon")
    def progress(self, obj):
        return f"{obj.done}/{obj.total}"

    @admin.display(description="Natija")
    def short_log(self, obj):
        return obj.log[:120]


class NotificationSettingsForm(forms.ModelForm):
    class Meta:
        model = NotificationSettings
        fields = "__all__"
        widgets = {"bot_token": forms.PasswordInput(render_value=True)}


@admin.register(NotificationSettings)
class NotificationSettingsAdmin(admin.ModelAdmin):
    """Bitta sozlama yozuvi: ro'yxat o'rniga to'g'ridan-to'g'ri tahrirlash sahifasi ochiladi."""

    form = NotificationSettingsForm
    fieldsets = [
        ("Admin bot", {"fields": ["admin_ids", "moderation_enabled", "bot_status"]}),
        (None, {"fields": ["enabled", "bot_token", "chat_id", "test_message"]}),
        ("Qachon xabar yuborilsin", {"fields": ["notify_new_server", "notify_server_error"]}),
    ]
    readonly_fields = ["test_message", "bot_status"]

    @admin.display(description="Bot holati")
    def bot_status(self, obj):
        if not settings.TELEGRAM_BOT_TOKEN:
            return "TELEGRAM_BOT_TOKEN muhit o'zgaruvchisi kiritilmagan."
        url = reverse("admin:videos_notificationsettings_webhook")
        return format_html(
            '<a class="button" href="{}">Botni ulash (webhook)</a>'
            '<p class="help">Odatda avtomatik ulanadi. Botga /start yozing — menyu chiqadi. '
            "ID'ingizni bilish uchun botga /id yozing.</p>",
            url,
        )

    def setup_webhook(self, request):
        from . import telegram_bot

        telegram_bot.remember_request(request)
        obj = NotificationSettings.load()
        try:
            url = telegram_bot.setup_webhook()
        except telegram_bot.TelegramBotError as exc:
            self.message_user(request, f"Ulanmadi: {exc}", messages.ERROR)
        else:
            self.message_user(request, f"Bot ulandi: {url}", messages.SUCCESS)
        return redirect(reverse("admin:videos_notificationsettings_change", args=[obj.pk]))

    def has_add_permission(self, request):
        return not NotificationSettings.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        obj = NotificationSettings.load()
        return redirect(reverse("admin:videos_notificationsettings_change", args=[obj.pk]))

    def get_urls(self):
        custom = [
            path(
                "test/",
                self.admin_site.admin_view(self.send_test),
                name="videos_notificationsettings_test",
            ),
            path(
                "webhook/",
                self.admin_site.admin_view(self.setup_webhook),
                name="videos_notificationsettings_webhook",
            ),
        ]
        return custom + super().get_urls()

    @admin.display(description="Tekshirish")
    def test_message(self, obj):
        url = reverse("admin:videos_notificationsettings_test")
        return format_html(
            '<a class="button" href="{}">Test xabar yuborish</a>'
            '<p class="help">Avval sozlamani saqlang, keyin bosing.</p>',
            url,
        )

    def send_test(self, request):
        obj = NotificationSettings.load()
        try:
            notify.send_now("✅ Tomosha: Telegram xabarnomalari ishlayapti.", obj)
        except notify.NotifyError as exc:
            self.message_user(request, f"Yuborilmadi: {exc}", messages.ERROR)
        else:
            self.message_user(request, "Test xabar yuborildi.", messages.SUCCESS)
        return redirect(reverse("admin:videos_notificationsettings_change", args=[obj.pk]))


@admin.register(AutoProvisionSettings)
class AutoProvisionSettingsAdmin(admin.ModelAdmin):
    """Bitta sozlama: har N daqiqada avtomatik yangi server yaratish."""

    fieldsets = [
        (None, {"fields": ["enabled", "interval_minutes", "quota_mb", "setup_cron", "max_accounts"]}),
        ("Holat", {"fields": ["last_run_at", "next_run", "last_result", "auto_count"]}),
    ]
    readonly_fields = ["last_run_at", "next_run", "last_result", "auto_count"]

    def has_add_permission(self, request):
        return not AutoProvisionSettings.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        obj = AutoProvisionSettings.load()
        return redirect(reverse("admin:videos_autoprovisionsettings_change", args=[obj.pk]))

    @admin.display(description="Keyingi ishga tushish")
    def next_run(self, obj):
        from datetime import timedelta

        from django.utils import timezone

        if not obj.enabled:
            return "O'chirilgan"
        if not obj.last_run_at:
            return "1 daqiqa ichida"
        return timezone.localtime(obj.last_run_at + timedelta(minutes=obj.interval_minutes)).strftime(
            "%d.%m.%Y %H:%M"
        )

    @admin.display(description="Avto-yaratilgan serverlar")
    def auto_count(self, obj):
        return Account.objects.filter(auto_created=True).count()


@admin.register(Worker)
class WorkerAdmin(admin.ModelAdmin):
    """Tashqi ffmpeg worker'lar. Yangi worker qo'shilganda token bir marta ko'rsatiladi."""

    list_display = ["name", "enabled", "online", "jobs_done", "jobs_failed", "last_seen_at", "last_status"]
    list_editable = ["enabled"]
    readonly_fields = ["last_seen_at", "last_status", "jobs_done", "jobs_failed", "created_at"]
    fields = ["name", "enabled", *readonly_fields]
    actions = ["rotate_token"]

    @admin.display(boolean=True, description="Onlayn")
    def online(self, obj):
        return obj.is_online()

    def save_model(self, request, obj, form, change):
        if change:
            return super().save_model(request, obj, form, change)
        worker, token = Worker.create_with_token(obj.name)
        obj.pk, obj.token_hash = worker.pk, worker.token_hash
        obj.enabled = form.cleaned_data.get("enabled", True)
        Worker.objects.filter(pk=worker.pk).update(enabled=obj.enabled)
        self.message_user(
            request,
            f"Worker «{worker.name}» tokeni (faqat hozir ko'rinadi, nusxalab oling): {token}",
            messages.WARNING,
        )

    @admin.action(description="🔑 Yangi token berish (eskisi ishlamay qoladi)")
    def rotate_token(self, request, queryset):
        import secrets

        for worker in queryset:
            token = "wk_" + secrets.token_urlsafe(32)
            Worker.objects.filter(pk=worker.pk).update(token_hash=Worker.hash_token(token))
            self.message_user(request, f"«{worker.name}» yangi tokeni: {token}", messages.WARNING)


@admin.register(Video)
class VideoAdmin(admin.ModelAdmin):
    list_display = ["title", "status", "worker_stage", "moderation", "progress", "watch", "short_log", "created_at"]
    list_filter = ["moderation", "status", "worker_stage", "is_short"]
    readonly_fields = ["uid", "status", "worker_stage", "worker", "lease_until", "log", "view_count", "like_count"]
    actions = ["process", "remove", "approve", "reject"]

    @admin.action(description="✅ Tasdiqlash (lentaga chiqarish)")
    def approve(self, request, queryset):
        n = queryset.update(moderation="approved")
        self.message_user(request, f"{n} ta video tasdiqlandi.", messages.SUCCESS)

    @admin.action(description="❌ Rad etish (lentadan yashirish)")
    def reject(self, request, queryset):
        n = queryset.update(moderation="rejected")
        self.message_user(request, f"{n} ta video rad etildi.", messages.WARNING)
    form = VideoAdminForm

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        form.base_fields["visibility"].initial = "public"
        return form

    def get_urls(self):
        custom = [
            path(
                "r2-presign/",
                self.admin_site.admin_view(self.r2_presign_view),
                name="videos_video_r2_presign",
            ),
        ]
        return custom + super().get_urls()

    def r2_presign_view(self, request):
        """Brauzer faylni to'g'ridan-to'g'ri R2'ga yuklashi uchun bir martalik havola beradi."""
        if request.method != "POST" or not (self.has_add_permission(request) or self.has_change_permission(request)):
            return JsonResponse({"error": "forbidden"}, status=403)
        if not r2.enabled():
            return JsonResponse({"error": "R2 sozlanmagan"}, status=400)
        try:
            filename = str(json.loads(request.body or b"{}").get("filename", ""))
        except ValueError:
            return JsonResponse({"error": "bad request"}, status=400)
        key = r2.new_key(filename)
        return JsonResponse({"key": key, "url": r2.presign_put(key)})

    def render_change_form(self, request, context, *args, **kwargs):
        context["r2_presign_url"] = reverse("admin:videos_video_r2_presign") if r2.enabled() else ""
        return super().render_change_form(request, context, *args, **kwargs)

    def save_model(self, request, obj, form, change):
        """Yangi fayl yoki yo'l berilgan bo'lsa, saqlash bilan birga bo'lish/yuklashni o'zi boshlaydi."""
        super().save_model(request, obj, form, change)
        new_input = (
            not change or {"source", "source_path", "source_key"} & set(form.changed_data)
        ) and obj.has_input()
        if not (new_input and settings.AUTO_PROCESS_ON_UPLOAD and settings.PROCESSING_ENABLED):
            return
        # Tranzaksiya yopilgach boshlanadi, aks holda fon oqimi hali saqlanmagan yozuvni topa olmaydi.
        transaction.on_commit(lambda: services.process_in_background(obj.pk))
        self.message_user(
            request,
            "Bo'lish va akkauntlarga yuklash avtomatik boshlandi. Holatni ko'rish uchun sahifani yangilang.",
        )

    @admin.display(description="Ko'rish")
    def watch(self, obj):
        if obj.status != "ready":
            return "-"
        return format_html('<a href="{}" target="_blank">ochish</a>', reverse("watch", args=[obj.uid]))

    @admin.display(description="Izoh / xato")
    def short_log(self, obj):
        return obj.log[:120]

    @admin.action(description="Bo'lish va akkauntlarga yuklash")
    def process(self, request, queryset):
        if not settings.PROCESSING_ENABLED:
            self.message_user(
                request,
                "Bu serverda video bo'lish/yuklash o'chirilgan (PROCESSING_ENABLED=0). "
                "Uni o'z kompyuteringizda bajaring: python manage.py process_video --id <id>",
                messages.ERROR,
            )
            return
        started = skipped = 0
        for video in queryset:
            # "processing" holatida qotib qolgan (server qayta ishga tushgan) video ham qayta boshlanadi.
            if services.process_in_background(video.pk):
                started += 1
            else:
                skipped += 1
        if started:
            self.message_user(
                request, f"{started} ta video fonda boshlandi. Holatni ko'rish uchun sahifani yangilang."
            )
        if skipped:
            self.message_user(request, f"{skipped} ta video allaqachon ishlanmoqda.", messages.WARNING)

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


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    """Ilovadagi kategoriyalar: tartibni, ko'rinishni va yuklashda tanlanishini shu yerdan boshqaring."""

    list_display = ["__str__", "kind", "name_ru", "name_en", "order", "enabled", "show_on_home", "allow_upload", "items"]
    list_editable = ["order", "enabled", "show_on_home", "allow_upload"]
    list_filter = ["kind", "enabled"]
    search_fields = ["name", "name_ru", "name_en"]
    fields = ["kind", "name", "name_ru", "name_en", "icon", "order", "enabled", "show_on_home", "allow_upload"]

    @admin.display(description="Kontent soni")
    def items(self, obj):
        if obj.kind == "music":
            return Track.objects.filter(genre__iexact=obj.name).count()
        return Video.objects.filter(category__iexact=obj.name).count()


class PlaylistItemInline(admin.TabularInline):
    model = PlaylistItem
    extra = 0
    raw_id_fields = ["video"]
    fields = ["position", "video", "added_at"]
    readonly_fields = ["added_at"]


@admin.register(Playlist)
class PlaylistAdmin(admin.ModelAdmin):
    list_display = ["title", "owner", "visibility", "videos", "updated_at"]
    list_filter = ["visibility"]
    search_fields = ["title", "uid", "owner__first_name", "owner__email"]
    raw_id_fields = ["owner"]
    readonly_fields = ["uid", "created_at", "updated_at"]
    inlines = [PlaylistItemInline]

    @admin.display(description="Videolar")
    def videos(self, obj):
        return obj.items.count()


@admin.register(Track)
class TrackAdmin(admin.ModelAdmin):
    list_display = ["title", "artist", "genre", "owner", "status", "moderation", "has_clip", "play_count", "created_at"]
    list_filter = ["status", "moderation", "genre"]
    list_editable = ["moderation"]
    search_fields = ["title", "artist", "album", "uid"]
    raw_id_fields = ["owner", "clip"]
    readonly_fields = ["uid", "listen", "audio_size", "status", "play_count", "like_count", "created_at"]
    fields = [
        "uid", "listen", "title", "artist", "album", "genre", "duration_seconds", "lyrics", "clip", "owner",
        "status", "moderation", "audio_size", "play_count", "like_count", "created_at",
    ]
    actions = ["approve", "reject"]

    @admin.display(boolean=True, description="Klip")
    def has_clip(self, obj):
        return bool(obj.clip_id)

    @admin.display(description="Tinglash")
    def listen(self, obj):
        if not obj.audio_key or obj.status != "ready" or not r2.enabled():
            return "—"
        return format_html('<audio controls preload="none" src="{}"></audio>', r2.presign_get(obj.audio_key, expires=3600))

    @admin.action(description="✅ Tasdiqlash")
    def approve(self, request, queryset):
        updated = queryset.filter(status="ready").update(moderation="approved")
        self.message_user(request, f"{updated} ta trek tasdiqlandi.")

    @admin.action(description="❌ Rad etish")
    def reject(self, request, queryset):
        updated = queryset.update(moderation="rejected")
        self.message_user(request, f"{updated} ta trek rad etildi.")

    def delete_model(self, request, obj):
        from .music_api import _delete_objects

        _delete_objects(obj)
        super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        from .music_api import _delete_objects

        for track in queryset:
            _delete_objects(track)
        super().delete_queryset(request, queryset)


@admin.register(AppUser)
class AppUserAdmin(admin.ModelAdmin):
    """Ilova foydalanuvchilari. "Ilova admini" yoqilsa, u ilovaning o'zida
    kategoriyalarni qo'shishi, tahrirlashi va o'chirishi mumkin."""

    list_display = ["__str__", "email", "email_verified", "is_admin", "stt_blocked", "created_at"]
    list_filter = ["is_admin", "email_verified", "stt_blocked"]
    list_editable = ["is_admin", "stt_blocked"]
    search_fields = ["email", "first_name", "last_name", "phone"]
    fields = ["first_name", "last_name", "email", "email_verified", "phone", "is_admin", "stt_blocked", "created_at"]
    readonly_fields = ["email", "email_verified", "created_at"]

    def has_add_permission(self, request):
        return False  # foydalanuvchilar faqat ilovadan ro'yxatdan o'tadi


@admin.register(CatalogTitle)
class CatalogTitleAdmin(admin.ModelAdmin):
    """kinolar.db katalogi: botga yuborilgan captiondagi "Kod" shu yerdagi ID."""

    list_display = ["id", "title", "alt_title", "kind", "year", "imdb", "video_count"]
    list_filter = ["kind"]
    search_fields = ["=id", "title", "alt_title"]

    @admin.display(description="Yuklangan")
    def video_count(self, obj):
        return obj.videos.count()


@admin.register(TelegramImport)
class TelegramImportAdmin(admin.ModelAdmin):
    list_display = ["id", "title", "code", "episode", "quality", "status", "size_mb", "video", "created_at"]
    list_filter = ["status", "quality"]
    search_fields = ["title", "caption", "=code"]
    raw_id_fields = ["catalog", "video"]
    readonly_fields = [f.name for f in TelegramImport._meta.fields]

    @admin.display(description="Hajmi")
    def size_mb(self, obj):
        return f"{obj.file_size / 1024 / 1024:.0f} MB" if obj.file_size else "—"

    def has_add_permission(self, request):
        return False


@admin.register(SttSubmission)
class SttSubmissionAdmin(admin.ModelAdmin):
    """Admin menyusidagi "STT dataset" havolasi: to'liq sahifa /admin/stt-dataset/ da."""

    def has_add_permission(self, request):
        return False

    def changelist_view(self, request, extra_context=None):
        return redirect("stt-dataset")


@admin.register(SttCrowdAction)
class SttCrowdActionAdmin(admin.ModelAdmin):
    """Ilovadagi "Ovoz bilan yordam" jurnali: tekshirish javoblari, o'qilgan gaplar, qo'shilgan gaplar.
    Spam qilgan foydalanuvchini "App users"da "STT'dan chetlatilgan" bilan to'xtating."""

    list_display = ["created_at", "user", "kind", "ref", "action", "result", "seconds"]
    list_filter = ["kind", "action"]
    search_fields = ["ref", "text", "user__first_name", "user__email"]
    date_hierarchy = "created_at"
    list_select_related = ["user"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(SttConsent)
class SttConsentAdmin(admin.ModelAdmin):
    list_display = ["user", "agreed_at", "revoked_at"]
    list_filter = [("revoked_at", admin.EmptyFieldListFilter)]
    list_select_related = ["user"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
