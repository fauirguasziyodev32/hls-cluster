import json
import os
import shutil
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import MagicMock, patch
from uuid import UUID

from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from videos import cronjob_service, pa, pa_provisioner, r2, services, social_auth, temp_mail
from videos.models import (
    Account,
    AppUser,
    AutoProvisionSettings,
    AutoReloadJob,
    Category,
    CronJobAccount,
    NotificationSettings,
    Playlist,
    ProvisionJob,
    Segment,
    Track,
    Video,
    VideoLike,
    WatchHistory,
    Worker,
)


class UsernameBuilderTests(TestCase):
    def test_build_pa_username_sanitizes_and_prefixes(self):
        username = pa_provisioner.build_pa_username(prefix="Ziyo-Dev!")
        self.assertTrue(username.startswith("ziyodev"))
        self.assertTrue(username.isalnum())
        self.assertLessEqual(len(username), 28)

    @patch(
        "videos.pa_provisioner.uuid.uuid4",
        return_value=UUID("01234567-89ab-cdef-0123-456789abcdef"),
    )
    def test_build_pa_username_uses_uuid_suffix(self, mock_uuid):
        username = pa_provisioner.build_pa_username(prefix="ziyodev")
        self.assertEqual(len(username), 28)
        self.assertEqual(username, "ziyodev0123456789abcdef01234")
        mock_uuid.assert_called_once_with()

    @patch("videos.pa_provisioner.PythonAnywhereRegistrar")
    @patch(
        "videos.pa_provisioner.build_pa_username",
        side_effect=["ziyodevband1234", "ziyodevyangi5678"],
    )
    def test_provision_account_retries_when_pythonanywhere_username_is_taken(
        self, mock_username, mock_registrar_class
    ):
        registrar = mock_registrar_class.return_value
        registrar.register.side_effect = [
            pa_provisioner.UsernameTakenError("username taken"),
            {
                "username": "ziyodevyangi5678",
                "email": "new@example.com",
                "password": "password",
                "api_token": "api-token",
            },
        ]

        account = pa_provisioner.provision_account(
            quota_mb=100, deploy=False
        )

        self.assertEqual(account.username, "ziyodevyangi5678")
        self.assertEqual(
            [call.kwargs["username"] for call in registrar.register.call_args_list],
            ["ziyodevband1234", "ziyodevyangi5678"],
        )
        self.assertEqual(mock_username.call_count, 2)

    @patch("videos.pa_provisioner.PythonAnywhereRegistrar")
    @patch("videos.pa_provisioner.build_pa_username", return_value="ziyodevband1234")
    def test_provision_account_does_not_retry_other_registration_errors(
        self, mock_username, mock_registrar_class
    ):
        registrar = mock_registrar_class.return_value
        registrar.register.side_effect = pa_provisioner.ProvisionError("email unavailable")

        with self.assertRaisesMessage(pa_provisioner.ProvisionError, "email unavailable"):
            pa_provisioner.provision_account(
                quota_mb=100, deploy=False
            )

        registrar.register.assert_called_once_with(username="ziyodevband1234")
        mock_username.assert_called_once()

    def test_registration_response_marks_taken_username_as_retryable(self):
        registrar = pa_provisioner.PythonAnywhereRegistrar()
        registrar.session = MagicMock()
        registrar.session.get.return_value.text = (
            '<input name="csrfmiddlewaretoken" value="csrf">'
        )
        registrar.session.post.return_value.content = (
            b'<ul class="errorlist"><li>This username is already taken. '
            b'Please choose another.</li></ul>'
        )

        with self.assertRaises(pa_provisioner.UsernameTakenError):
            registrar._register_with_client(
                "ziyodevband1234", "test@example.com", MagicMock(), 90
            )

    @patch("videos.pa_provisioner.PythonAnywhereRegistrar")
    @patch("videos.pa_provisioner.build_pa_username")
    def test_provision_account_stops_after_five_taken_usernames(
        self, mock_username, mock_registrar_class
    ):
        mock_username.side_effect = [f"ziyodevband{index:04}" for index in range(5)]
        mock_registrar_class.return_value.register.side_effect = (
            pa_provisioner.UsernameTakenError("username taken")
        )

        with self.assertRaisesMessage(
            pa_provisioner.ProvisionError,
            "PythonAnywhere'da 5 urinishda bo'sh username topilmadi.",
        ):
            pa_provisioner.provision_account(
                quota_mb=100, deploy=False
            )

        self.assertEqual(mock_username.call_count, 5)
        self.assertEqual(
            mock_registrar_class.return_value.register.call_count, 5
        )


class AllocationAutoProvisionTests(TestCase):
    @override_settings(PA_AUTO_CREATE_ACCOUNTS=True, PA_AUTO_QUOTA_MB=2, AUTO_SETUP_CRONJOB=False)
    @patch("videos.services.pa_provisioner.provision_account")
    def test_allocate_auto_provisions_when_quota_insufficient(self, mock_provision):
        video = Video.objects.create(title="Test Kino")
        for i in range(3):
            Segment.objects.create(
                video=video,
                index=i,
                filename=f"seg_{i:05d}.ts",
                duration=10.0,
                size=1024 * 1024,  # 1 MB each -> 3 MB total
            )

        unallocated_counts = []

        def fake_provision(**kwargs):
            unallocated_counts.append(video.segments.filter(account__isnull=True).count())
            idx = Account.objects.count() + 1
            return Account.objects.create(
                username=f"ziyodevtestkino{idx}",
                api_token=f"tok_{idx}",
                quota_mb=2,
                auto_created=True,
            )

        mock_provision.side_effect = fake_provision
        services.allocate(video)

        self.assertEqual(mock_provision.call_count, 2)
        self.assertEqual(unallocated_counts, [3, 3])
        self.assertEqual(video.segments.filter(account__isnull=True).count(), 0)

    @override_settings(PA_AUTO_CREATE_ACCOUNTS=True, PA_AUTO_QUOTA_MB=200, AUTO_SETUP_CRONJOB=False)
    @patch("videos.services.pa_provisioner.provision_account")
    def test_420_mb_video_precreates_three_200_mb_accounts_before_assignment(self, mock_provision):
        video = Video.objects.create(title="420 MB video")
        for index, size_mb in enumerate((140, 140, 140)):
            Segment.objects.create(
                video=video,
                index=index,
                filename=f"seg_{index:05d}.ts",
                duration=10.0,
                size=size_mb * 1024 * 1024,
            )

        unallocated_counts = []

        def fake_provision(**kwargs):
            unallocated_counts.append(video.segments.filter(account__isnull=True).count())
            idx = Account.objects.count() + 1
            return Account.objects.create(
                username=f"ziyodevlarge{idx}",
                api_token=f"tok_{idx}",
                quota_mb=kwargs["quota_mb"],
                auto_created=True,
            )

        mock_provision.side_effect = fake_provision
        services.allocate(video)

        self.assertEqual(mock_provision.call_count, 3)
        self.assertEqual(unallocated_counts, [3, 3, 3])
        self.assertEqual(
            list(video.segments.values_list("account__quota_mb", flat=True)),
            [200, 200, 200],
        )

    @override_settings(PA_AUTO_CREATE_ACCOUNTS=True, PA_AUTO_QUOTA_MB=2, AUTO_SETUP_CRONJOB=False)
    @patch("videos.services.pa_provisioner.provision_account")
    def test_existing_free_quota_is_used_before_creating_accounts(self, mock_provision):
        existing = Account.objects.create(
            username="ziyodevreuse", api_token="reuse_token", quota_mb=2
        )
        previous_video = Video.objects.create(title="Previous")
        Segment.objects.create(
            video=previous_video,
            index=0,
            filename="used.ts",
            duration=10.0,
            size=1024 * 1024,
            account=existing,
        )
        video = Video.objects.create(title="Reuse free quota")
        for index in range(3):
            Segment.objects.create(
                video=video,
                index=index,
                filename=f"new_{index:05d}.ts",
                duration=10.0,
                size=1024 * 1024,
            )

        mock_provision.side_effect = lambda **kwargs: Account.objects.create(
            username="ziyodevnewprofile",
            api_token="new_profile_token",
            quota_mb=kwargs["quota_mb"],
            auto_created=True,
        )

        services.allocate(video)

        self.assertEqual(mock_provision.call_count, 1)
        self.assertEqual(video.segments.filter(account=existing).count(), 1)
        self.assertEqual(video.segments.filter(account__auto_created=True).count(), 2)

    @override_settings(PA_AUTO_CREATE_ACCOUNTS=True, PA_AUTO_QUOTA_MB=2, AUTO_SETUP_CRONJOB=False)
    @patch("videos.services.pa_provisioner.provision_account")
    def test_inadequate_created_quota_fails_before_segments_are_assigned(self, mock_provision):
        video = Video.objects.create(title="Quota mismatch")
        for index in range(2):
            Segment.objects.create(
                video=video,
                index=index,
                filename=f"mismatch_{index:05d}.ts",
                duration=10.0,
                size=1024 * 1024,
            )
        mock_provision.side_effect = lambda **kwargs: Account.objects.create(
            username="ziyodevtoo_small",
            api_token="small_quota_token",
            quota_mb=1,
            auto_created=True,
        )

        with self.assertRaisesMessage(services.ProcessError, "quota'si"):
            services.allocate(video)

        self.assertEqual(video.segments.filter(account__isnull=True).count(), 2)


class CronJobServiceTests(TestCase):
    def setUp(self):
        self.pa_acc1 = Account.objects.create(username="ziyodevnode1", api_token="pa_tok_1", reload_interval_days=7)
        self.pa_acc2 = Account.objects.create(username="ziyodevnode2", api_token="pa_tok_2", reload_interval_days=14)
        self.cron1 = CronJobAccount.objects.create(name="Key 1", api_key="ck_1", max_jobs=1)
        self.cron2 = CronJobAccount.objects.create(name="Key 2", api_key="ck_2", max_jobs=5)

    @patch("videos.cronjob_service.requests.put")
    def test_multi_key_distribution_respects_max_jobs(self, mock_put):
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.side_effect = [{"jobId": 101}, {"jobId": 202}]
        mock_put.return_value = mock_resp

        job1 = cronjob_service.setup_autoreload_for_account(self.pa_acc1, interval_days=7)
        job2 = cronjob_service.setup_autoreload_for_account(self.pa_acc2, interval_days=14)

        self.assertEqual(job1.cron_account, self.cron1)
        self.assertEqual(job2.cron_account, self.cron2)
        self.assertEqual(job1.interval_days, 7)
        self.assertEqual(job2.interval_days, 14)

    @patch("videos.cronjob_service.requests.put")
    def test_failover_to_second_key_on_limit_error(self, mock_put):
        err_resp = MagicMock(status_code=429, text="Limit reached")
        ok_resp = MagicMock(status_code=200)
        ok_resp.json.return_value = {"jobId": 303}
        mock_put.side_effect = [err_resp, ok_resp]

        job = cronjob_service.setup_autoreload_for_account(self.pa_acc1, interval_days=7)
        self.assertEqual(job.cron_account, self.cron2)
        self.assertEqual(job.job_id, 303)

    def test_schedule_weekly_and_biweekly(self):
        weekly = cronjob_service.build_schedule(self.pa_acc1, interval_days=7)
        biweekly = cronjob_service.build_schedule(self.pa_acc2, interval_days=14)
        self.assertEqual(weekly["mdays"], [-1])
        self.assertEqual(len(weekly["wdays"]), 1)
        self.assertEqual(len(biweekly["mdays"]), 2)
        self.assertEqual(biweekly["wdays"], [-1])


class AutoReloadEndpointTests(TestCase):
    def setUp(self):
        self.acc_due = Account.objects.create(
            username="ziyodevdue",
            api_token="tok_due",
            reload_interval_days=7,
            last_reload_at=timezone.now() - timedelta(days=8),
        )
        self.acc_fresh = Account.objects.create(
            username="ziyodevfresh",
            api_token="tok_fresh",
            reload_interval_days=7,
            last_reload_at=timezone.now() - timedelta(days=2),
        )

    @override_settings(AUTORELOAD_SECRET="secret123")
    def test_reload_endpoint_rejects_bad_secret(self):
        res = self.client.get(f"/api/accounts/{self.acc_due.pk}/reload/?key=wrong")
        self.assertEqual(res.status_code, 403)

    @override_settings(AUTORELOAD_SECRET="secret123")
    @patch("videos.views.pa.reload_node")
    def test_reload_due_accounts_only_reloads_due(self, mock_reload):
        res = self.client.get("/api/autoreload/due/?key=secret123")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["reloaded"], ["ziyodevdue"])
        mock_reload.assert_called_once_with(self.acc_due)


class TelegramBotTests(TestCase):
    @override_settings(
        TELEGRAM_BOT_TOKEN="bot-token",
        TELEGRAM_ADMIN_ID=12345,
        TELEGRAM_WEBHOOK_SECRET="webhook-secret",
    )
    @patch("videos.views.telegram_bot.handle_update")
    def test_webhook_requires_secret_and_forwards_update(self, mock_handle):
        body = {"message": {"from": {"id": 12345}, "chat": {"id": 12345, "type": "private"}, "text": "/start"}}
        denied = self.client.post("/telegram/webhook/", data=body, content_type="application/json")
        self.assertEqual(denied.status_code, 403)
        mock_handle.assert_not_called()

        accepted = self.client.post(
            "/telegram/webhook/",
            data=body,
            content_type="application/json",
            HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN="webhook-secret",
        )
        self.assertEqual(accepted.status_code, 200)
        mock_handle.assert_called_once()

    @override_settings(TELEGRAM_ADMIN_ID=12345)
    @patch("videos.telegram_bot.send_message")
    def test_start_only_answers_configured_admin(self, mock_send):
        from videos.telegram_bot import handle_message

        request = MagicMock()
        authorized = {"from": {"id": 12345}, "chat": {"id": 12345, "type": "private"}, "text": "/start"}
        handle_message(request, authorized)
        mock_send.assert_called_once()
        self.assertIn("admin boti", mock_send.call_args.args[1])

        mock_send.reset_mock()
        unauthorized = {"from": {"id": 999}, "chat": {"id": 999, "type": "private"}, "text": "/start"}
        handle_message(request, unauthorized)
        # Begonaga faqat "admin emassiz" va uning ID'si aytiladi.
        mock_send.assert_called_once()
        self.assertIn("faqat admin", mock_send.call_args.args[1])

        mock_send.reset_mock()
        handle_message(request, {**unauthorized, "text": "/status"})
        mock_send.assert_not_called()

    @override_settings(TELEGRAM_ADMIN_ID=12345, PROCESSING_ENABLED=True)
    @patch("videos.services.process_in_background")
    @patch("videos.telegram_bot.save_telegram_video")
    @patch("videos.telegram_bot.send_message")
    def test_admin_video_is_saved_and_processing_started(
        self, mock_send, mock_save, mock_process
    ):
        from videos.telegram_bot import handle_message

        video = Video.objects.create(title="Telegram video")
        mock_save.return_value = video
        message = {
            "from": {"id": 12345},
            "chat": {"id": 12345, "type": "private"},
            "video": {"file_id": "file-id"},
        }
        handle_message(MagicMock(), message)
        mock_save.assert_called_once_with(message)
        mock_process.assert_called_once_with(video.pk)
        self.assertIn(video.uid, mock_send.call_args.args[1])

    @override_settings(TELEGRAM_ADMIN_ID=12345, MANAGER_PUBLIC_URL="https://manager.example")
    def test_videos_command_lists_ready_video_link(self):
        from videos.telegram_bot import videos_text

        video = Video.objects.create(title="Test upload")
        video.status = "ready"
        video.save(update_fields=["status"])
        text, markup = videos_text(MagicMock())
        self.assertIn("Test upload", text)
        buttons = [b["callback_data"] for row in markup["inline_keyboard"] for b in row]
        self.assertIn(f"vid:ask:{video.uid}", buttons)

    @override_settings(TELEGRAM_BOT_TOKEN="bot-token")
    @patch("videos.telegram_bot.requests.get")
    @patch("videos.telegram_bot._api_request")
    def test_video_file_is_saved_to_media_storage(self, mock_api, mock_get):
        import tempfile
        from django.test import override_settings
        from videos.telegram_bot import save_telegram_video

        mock_api.return_value = {"file_path": "videos/sample.mp4", "file_size": 11}
        response = MagicMock()
        response.iter_content.return_value = [b"video-bytes"]
        mock_get.return_value = response
        message = {
            "video": {"file_id": "file-id", "file_size": 11},
            "caption": "From Telegram",
        }

        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                video = save_telegram_video(message)
                self.assertEqual(video.title, "From Telegram")
                with open(video.source.path, "rb") as saved:
                    self.assertEqual(saved.read(), b"video-bytes")

    @override_settings(TELEGRAM_BOT_TOKEN="bot-token")
    @patch("videos.telegram_bot._api_request")
    def test_oversized_video_is_rejected_before_download(self, mock_api):
        from videos.telegram_bot import TelegramBotError, save_telegram_video

        with self.assertRaises(TelegramBotError):
            save_telegram_video(
                {"video": {"file_id": "file-id", "file_size": 20 * 1024 * 1024 + 1}}
            )
        mock_api.assert_not_called()


class TempMailFallbackTests(TestCase):
    @patch.object(temp_mail.GuerrillaMailClient, "create_inbox", return_value="fallback@guerrillamailblock.com")
    @patch.object(temp_mail.MailTmClient, "create_inbox", side_effect=RuntimeError("Mail.tm down"))
    def test_create_temp_mail_falls_back_to_guerrillamail(self, mock_mailtm, mock_guerrilla):
        client = temp_mail.create_temp_mail(provider="mail.tm", fallback=True)
        self.assertIsInstance(client, temp_mail.GuerrillaMailClient)
        mock_mailtm.assert_called_once()
        mock_guerrilla.assert_called_once()

    def test_wait_for_confirmation_url_extracts_pythonanywhere_link(self):
        client = temp_mail.MailTmClient()
        client.email = "test@mail.tm"
        client.list_messages = lambda: [{"id": "1", "from": {"address": "noreply@pythonanywhere.com"}}]
        client.get_message_text = lambda msg: (
            "Click https://www.pythonanywhere.com/registration/confirm/abc123/ to confirm."
        )
        url = client.wait_for_confirmation_url(timeout=5, poll_interval=0)
        self.assertEqual(url, "https://www.pythonanywhere.com/registration/confirm/abc123/")


class BackgroundProvisionTests(TestCase):
    @patch("videos.pa_provisioner.threading.Thread")
    def test_provision_accounts_in_background_creates_job_and_starts_thread(self, mock_thread):
        job = pa_provisioner.provision_accounts_in_background(title="kino", count=3, quota_mb=300)
        self.assertEqual(job.total, 3)
        self.assertEqual(job.done, 0)
        self.assertEqual(job.status, "running")
        mock_thread.assert_called_once()
        mock_thread.return_value.start.assert_called_once()


class TokenSanitizationTests(TestCase):
    def test_zero_width_space_stripped_from_token(self):
        acc = Account.objects.create(username="ziyodevclean\u200b", api_token="abc\u200b123 \n")
        self.assertEqual(acc.username, "ziyodevclean")
        self.assertEqual(acc.api_token, "abc123")
        self.assertEqual(pa._clean_token("xyz\u200b789 "), "xyz789")

    def test_extract_api_token_from_code_element(self):
        token = "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2"
        html = f'<html><body><div class="well"><code>{token}</code></div></body></html>'
        self.assertEqual(pa_provisioner._extract_api_token(html), token)

    def test_extract_api_token_from_input_element(self):
        token = "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2"
        html = f'<input name="api_token" value="{token}">'
        self.assertEqual(pa_provisioner._extract_api_token(html), token)


class SourceCleanupTests(TestCase):
    """Asl fayl yuklashdan keyin va video o'chirilganda diskdan o'chishi."""

    def setUp(self):
        import tempfile
        from django.test import override_settings

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        ov = override_settings(MEDIA_ROOT=self.tmp.name, HLS_WORK_DIR=self.tmp.name + "/hls")
        ov.enable()
        self.addCleanup(ov.disable)

    def _video(self, **kwargs):
        from django.core.files.base import ContentFile
        from videos.models import Video

        video = Video.objects.create(title="t", **kwargs)
        if "source_path" not in kwargs:
            video.source.save("clip.mp4", ContentFile(b"data"))
        return video

    def _process(self, video, fail=False):
        from unittest import mock
        from videos import services

        def boom(v):
            raise services.ProcessError("yuklash xatosi")

        with mock.patch.object(services, "remove_from_nodes"), mock.patch.object(services, "split"), \
                mock.patch.object(services, "generate_thumbnail"), \
                mock.patch.object(services, "allocate"), \
                mock.patch.object(services, "upload", side_effect=boom if fail else None):
            return services.process_video(video.pk)

    def test_uploaded_source_removed_after_success(self):
        import os

        video = self._video()
        path = video.source.path
        video = self._process(video)
        video.refresh_from_db()
        self.assertEqual(video.status, "ready")
        self.assertFalse(os.path.exists(path))
        self.assertFalse(video.source)

    def test_source_kept_on_error(self):
        import os

        video = self._video()
        path = video.source.path
        video = self._process(video, fail=True)
        self.assertEqual(video.status, "error")
        self.assertTrue(os.path.exists(path))

    def test_source_path_file_never_touched(self):
        import os

        own = os.path.join(self.tmp.name, "mine.mp4")
        open(own, "wb").write(b"data")
        video = self._process(self._video(source_path=own))
        self.assertEqual(video.status, "ready")
        self.assertTrue(os.path.exists(own))
        video.delete()
        self.assertTrue(os.path.exists(own))

    def test_setting_off_keeps_source(self):
        import os
        from django.test import override_settings

        video = self._video()
        path = video.source.path
        with override_settings(DELETE_SOURCE_AFTER_UPLOAD=False):
            self._process(video)
        self.assertTrue(os.path.exists(path))

    def test_delete_video_removes_source_and_workdir(self):
        import os
        from django.conf import settings

        video = self._video()
        path = video.source.path
        work = os.path.join(settings.HLS_WORK_DIR, video.uid)
        os.makedirs(work)
        video.delete()
        self.assertFalse(os.path.exists(path))
        self.assertFalse(os.path.exists(work))


class BackgroundProcessingTests(TestCase):
    """Bir video ikki marta parallel boshlanmasligi va qotib qolgan video qayta boshlanishi."""

    def test_second_start_is_refused_while_running_then_allowed(self):
        import threading
        from unittest import mock
        from videos import services

        release, entered = threading.Event(), threading.Event()

        def slow(video_id):
            entered.set()
            release.wait(5)

        with mock.patch.object(services, "process_video", side_effect=slow), \
                mock.patch.object(services, "close_old_connections"):
            self.assertTrue(services.process_in_background(123))
            self.assertTrue(entered.wait(5))
            self.assertTrue(services.is_running(123))
            self.assertFalse(services.process_in_background(123))
            release.set()
            for _ in range(100):
                if not services.is_running(123):
                    break
                threading.Event().wait(0.02)
            self.assertFalse(services.is_running(123))
            self.assertTrue(services.process_in_background(123))
            release.set()

    def test_missing_tool_gives_clear_error(self):
        import tempfile
        from videos import services
        from videos.models import Video

        with tempfile.NamedTemporaryFile(suffix=".mp4") as f, override_settings(FFPROBE_BIN="no-such-ffprobe-bin"):
            video = Video.objects.create(title="t", source_path=f.name)
            with self.assertRaisesMessage(services.ProcessError, "no-such-ffprobe-bin"):
                services.split(video)


class AutoProcessOnSaveTests(TestCase):
    """Admin'da fayl yuklab saqlanganda jarayon o'zi boshlanishi."""

    def setUp(self):
        import tempfile
        from django.contrib.auth import get_user_model

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        ov = override_settings(MEDIA_ROOT=self.tmp.name, HLS_WORK_DIR=self.tmp.name + "/hls")
        ov.enable()
        self.addCleanup(ov.disable)
        get_user_model().objects.create_superuser("admin", "a@example.com", "pw")
        self.client.login(username="admin", password="pw")

    def _add(self, **extra):
        from django.core.files.uploadedfile import SimpleUploadedFile

        data = {"title": "t", "source_path": "", **extra}
        if "source_path" not in extra:
            data["source"] = SimpleUploadedFile("clip.mp4", b"data", content_type="video/mp4")
        with patch.object(services, "process_in_background") as start, self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post("/admin/videos/video/add/", data)
        errors = resp.context["adminform"].form.errors if resp.status_code == 200 else b""
        self.assertEqual(resp.status_code, 302, errors)
        return start, Video.objects.latest("id")

    def test_upload_starts_processing(self):
        start, video = self._add()
        start.assert_called_once_with(video.pk)

    def test_source_path_starts_processing(self):
        start, video = self._add(source_path="/tmp/some.mp4")
        start.assert_called_once_with(video.pk)

    def test_title_edit_does_not_restart(self):
        _, video = self._add()
        with patch.object(services, "process_in_background") as start, self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post(
                f"/admin/videos/video/{video.pk}/change/", {"title": "yangi nom", "source_path": ""}
            )
        self.assertEqual(resp.status_code, 302)
        start.assert_not_called()

    def test_disabled_by_settings(self):
        with override_settings(AUTO_PROCESS_ON_UPLOAD=False):
            start, _ = self._add()
        start.assert_not_called()
        with override_settings(PROCESSING_ENABLED=False):
            start, _ = self._add()
        start.assert_not_called()


R2_TEST = dict(
    R2_ENDPOINT_URL="https://acc.r2.cloudflarestorage.com",
    R2_BUCKET="bucket",
    R2_ACCESS_KEY_ID="test-access-key",
    R2_SECRET_ACCESS_KEY="test-secret-key",
)


@override_settings(**R2_TEST)
class R2Tests(TestCase):
    """R2: havola yaratish, admin endpoint, R2'dan qayta ishlash va tozalash."""

    def setUp(self):
        from django.contrib.auth import get_user_model

        get_user_model().objects.create_superuser("admin", "a@example.com", "pw")

    def test_signature_matches_aws_published_example(self):
        """AWS hujjatidagi rasmiy SigV4 presigned URL namunasi bilan solishtirish."""
        from datetime import datetime, timezone
        from videos import r2

        url = r2.sign_url(
            "GET", "examplebucket.s3.amazonaws.com", "/test.txt",
            "AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
            expires=86400, region="us-east-1", now=datetime(2013, 5, 24, tzinfo=timezone.utc),
        )
        self.assertTrue(
            url.endswith("X-Amz-Signature=aeeed9bbccd4d02ee5c0109b86d86835f995330da4c265957d157751f604d404"), url
        )

    def test_presigned_urls_are_built_offline(self):
        from videos import r2

        key = r2.new_key("../../My Video (1).MOV")
        self.assertRegex(key, r"^sources/[0-9a-f]{32}/[A-Za-z0-9._-]+$")
        put, get = r2.presign_put(key), r2.presign_get(key)
        for url in (put, get):
            self.assertTrue(url.startswith(f"https://acc.r2.cloudflarestorage.com/bucket/{key}?"))
            self.assertIn("X-Amz-Signature=", url)
            self.assertNotIn("test-secret-key", url)

    def test_presign_endpoint_requires_staff(self):
        resp = self.client.post("/admin/videos/video/r2-presign/", "{}", content_type="application/json")
        self.assertEqual(resp.status_code, 302)  # login sahifasiga yo'naltiradi
        self.client.login(username="admin", password="pw")
        resp = self.client.post(
            "/admin/videos/video/r2-presign/", '{"filename": "clip.mp4"}', content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["key"].endswith("/clip.mp4"))
        self.assertIn(data["key"], data["url"])
        self.assertEqual(self.client.get("/admin/videos/video/r2-presign/").status_code, 403)

    def test_endpoint_reports_when_r2_not_configured(self):
        self.client.login(username="admin", password="pw")
        with override_settings(R2_BUCKET=""):
            resp = self.client.post("/admin/videos/video/r2-presign/", "{}", content_type="application/json")
        self.assertEqual(resp.status_code, 400)

    def test_form_shows_upload_widget_only_when_enabled(self):
        self.client.login(username="admin", password="pw")
        self.assertContains(self.client.get("/admin/videos/video/add/"), "const presignUrl")
        with override_settings(R2_BUCKET=""):
            self.assertNotContains(self.client.get("/admin/videos/video/add/"), "const presignUrl")

    def test_saving_with_source_key_starts_processing(self):
        self.client.login(username="admin", password="pw")
        with patch.object(services, "process_in_background") as start, self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post(
                "/admin/videos/video/add/", {"title": "t", "source_path": "", "source_key": "sources/abc/clip.mp4"}
            )
        self.assertEqual(resp.status_code, 302)
        start.assert_called_once_with(Video.objects.latest("id").pk)

    def test_resolve_source_uses_presigned_url(self):
        video = Video.objects.create(title="t", source_key="sources/abc/clip.mp4")
        with patch("videos.r2.exists", return_value=True):
            self.assertIn("/bucket/sources/abc/clip.mp4?", services.resolve_source(video))
        with patch("videos.r2.exists", return_value=False):
            with self.assertRaisesMessage(services.ProcessError, "R2'da fayl topilmadi"):
                services.resolve_source(video)
        with override_settings(R2_BUCKET=""):
            with self.assertRaisesMessage(services.ProcessError, "R2 sozlanmagan"):
                services.resolve_source(video)

    def test_r2_object_deleted_after_success_and_kept_on_error(self):
        def run(fail):
            video = Video.objects.create(title="t", source_key="sources/abc/clip.mp4")
            effect = services.ProcessError("x") if fail else None
            with patch.object(services, "remove_from_nodes"), patch.object(services, "split"), \
                    patch.object(services, "generate_thumbnail"), \
                    patch.object(services, "allocate"), patch.object(services, "upload", side_effect=effect), \
                    patch("videos.r2.delete") as delete:
                services.process_video(video.pk)
            video.refresh_from_db()
            return video, delete

        video, delete = run(fail=False)
        delete.assert_called_once_with("sources/abc/clip.mp4")
        self.assertEqual((video.status, video.source_key), ("ready", ""))

        video, delete = run(fail=True)
        delete.assert_not_called()
        self.assertEqual((video.status, video.source_key), ("error", "sources/abc/clip.mp4"))

    def test_deleting_video_deletes_r2_object(self):
        video = Video.objects.create(title="t", source_key="sources/abc/clip.mp4")
        with patch("videos.r2.delete") as delete:
            video.delete()
        delete.assert_called_once_with("sources/abc/clip.mp4")


@override_settings(
    VIDEO_API_KEY="test-video-api-key",
    VIDEO_API_MAX_UPLOAD_MB=1,
    PROCESSING_ENABLED=True,
    R2_ENDPOINT_URL="",
    R2_BUCKET="",
    R2_ACCESS_KEY_ID="",
    R2_SECRET_ACCESS_KEY="",
)
class VideoApiTests(TestCase):
    api_header = {"HTTP_X_API_KEY": "test-video-api-key"}

    def test_generate_thumbnail_saves_image_to_local_storage(self):
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / "source.mp4"
            source.write_bytes(b"source")
            video = Video.objects.create(title="Thumbnail", source_path=str(source))

            def fake_ffmpeg(command, **kwargs):
                Path(command[-1]).write_bytes(b"jpeg-preview")
                return SimpleNamespace(returncode=0, stderr="")

            with override_settings(
                MEDIA_ROOT=root,
                HLS_WORK_DIR=str(Path(root) / "hls"),
                R2_ENDPOINT_URL="",
                R2_BUCKET="",
                R2_ACCESS_KEY_ID="",
                R2_SECRET_ACCESS_KEY="",
            ):
                with patch("videos.services.subprocess.run", side_effect=fake_ffmpeg):
                    services.generate_thumbnail(video)

                video.refresh_from_db()
                self.assertTrue(video.thumbnail.name.startswith("thumbnails/"))
                with video.thumbnail.open("rb") as thumbnail:
                    self.assertEqual(thumbnail.read(), b"jpeg-preview")

    @override_settings(**R2_TEST)
    def test_generate_thumbnail_persists_to_r2_when_enabled(self):
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / "source.mp4"
            source.write_bytes(b"source")
            video = Video.objects.create(title="R2 thumbnail", source_path=str(source))

            def fake_ffmpeg(command, **kwargs):
                Path(command[-1]).write_bytes(b"jpeg-preview")
                return SimpleNamespace(returncode=0, stderr="")

            with override_settings(HLS_WORK_DIR=str(Path(root) / "hls")):
                with patch("videos.services.subprocess.run", side_effect=fake_ffmpeg), patch(
                    "videos.services.r2.put_bytes"
                ) as put:
                    services.generate_thumbnail(video)

            video.refresh_from_db()
            self.assertEqual(video.thumbnail_key, f"thumbnails/{video.uid}.jpg")
            self.assertFalse(video.thumbnail)
            put.assert_called_once_with(video.thumbnail_key, b"jpeg-preview", "image/jpeg")

    def test_api_requires_configured_key(self):
        response = self.client.get("/api/v1/videos/")
        self.assertEqual(response.status_code, 401)

        with override_settings(VIDEO_API_KEY=""):
            response = self.client.get("/api/v1/videos/", **self.api_header)
        self.assertEqual(response.status_code, 503)

    def test_list_and_detail_return_status_progress_and_playback_links(self):
        video = Video.objects.create(title="Published video")
        video.status = "ready"
        video.playlist = "#EXTM3U\n"
        video.save(update_fields=["status", "playlist"])
        Segment.objects.create(
            video=video,
            index=0,
            filename="seg_00000.ts",
            duration=10,
            size=100,
            uploaded=True,
        )

        response = self.client.get("/api/v1/videos/?status=ready", **self.api_header)
        self.assertEqual(response.status_code, 200)
        item = response.json()["results"][0]
        self.assertEqual(item["uid"], video.uid)
        self.assertEqual(item["progress"], {"uploaded_segments": 1, "total_segments": 1})
        self.assertIn(f"/watch/{video.uid}/", item["watch_url"])
        self.assertIn(f"/v/{video.uid}/index.m3u8", item["playlist_url"])

        detail = self.client.get(f"/api/v1/videos/{video.uid}/", **self.api_header)
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json()["video"]["title"], "Published video")

    def test_multipart_upload_starts_processing(self):
        import tempfile
        from django.core.files.uploadedfile import SimpleUploadedFile

        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                with patch("videos.api.services.process_in_background", return_value=True) as start:
                    response = self.client.post(
                        "/api/v1/videos/",
                        {
                            "file": SimpleUploadedFile("clip.mp4", b"video-data", content_type="video/mp4"),
                            "title": "API upload",
                            "transcode": "false",
                        },
                        **self.api_header,
                    )

        self.assertEqual(response.status_code, 202)
        video = Video.objects.get(title="API upload")
        self.assertEqual(video.status, "processing")
        self.assertTrue(video.source)
        start.assert_called_once_with(video.pk)

    @override_settings(**R2_TEST)
    def test_presigned_upload_creates_video_and_can_start_processing(self):
        with patch("videos.api.r2.presign_put", return_value="https://r2.example/upload") as sign:
            response = self.client.post(
                "/api/v1/videos/presign/",
                data='{"filename":"clip.mp4","title":"R2 upload"}',
                content_type="application/json",
                **self.api_header,
            )
        self.assertEqual(response.status_code, 201)
        data = response.json()
        video = Video.objects.get(uid=data["video"]["uid"])
        self.assertTrue(video.source_key.startswith("sources/"))
        self.assertEqual(data["upload"]["url"], "https://r2.example/upload")
        sign.assert_called_once_with(video.source_key)

        with patch("videos.api.r2.exists", return_value=True), patch(
            "videos.api.services.process_in_background", return_value=True
        ) as start:
            response = self.client.post(
                f"/api/v1/videos/{video.uid}/process/", **self.api_header
            )
        self.assertEqual(response.status_code, 202)
        start.assert_called_once_with(video.pk)

    def test_local_thumbnail_is_served_and_missing_thumbnail_is_explicit(self):
        import tempfile
        from django.core.files.base import ContentFile

        video = Video.objects.create(title="With thumbnail")
        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                video.thumbnail.save("poster.jpg", ContentFile(b"jpeg-data"), save=True)
                response = self.client.get(
                    f"/api/v1/videos/{video.uid}/thumbnail/", **self.api_header
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response["Content-Type"], "image/jpeg")
                self.assertEqual(b"".join(response.streaming_content), b"jpeg-data")

        missing = Video.objects.create(title="No thumbnail")
        response = self.client.get(
            f"/api/v1/videos/{missing.uid}/thumbnail/", **self.api_header
        )
        self.assertEqual(response.status_code, 404)

    @override_settings(**R2_TEST)
    def test_r2_thumbnail_redirects_to_short_lived_presigned_url(self):
        video = Video.objects.create(title="R2 thumbnail", thumbnail_key="thumbnails/test.jpg")
        with patch("videos.api.r2.presign_get", return_value="https://r2.example/poster.jpg") as sign:
            response = self.client.get(
                f"/api/v1/videos/{video.uid}/thumbnail/", **self.api_header
            )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "https://r2.example/poster.jpg")
        sign.assert_called_once_with("thumbnails/test.jpg", expires=300)

    def test_process_endpoint_rejects_missing_source(self):
        video = Video.objects.create(title="No source")
        response = self.client.post(
            f"/api/v1/videos/{video.uid}/process/", **self.api_header
        )
        self.assertEqual(response.status_code, 409)

    def test_delete_endpoint_removes_video(self):
        video = Video.objects.create(title="Delete me")
        with patch("videos.api.services.remove_from_nodes") as remove:
            response = self.client.delete(
                f"/api/v1/videos/{video.uid}/", **self.api_header
            )
        self.assertEqual(response.status_code, 204)
        remove.assert_called_once()
        self.assertFalse(Video.objects.filter(pk=video.pk).exists())


@override_settings(
    **R2_TEST,
    PROCESSING_ENABLED=True,
    VIDEO_API_MAX_UPLOAD_MB=1,
    REQUIRE_EMAIL_VERIFICATION=True,
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    DEFAULT_FROM_EMAIL="noreply@example.com",
)
class MobileApiTests(TestCase):
    def setUp(self):
        response = self.client.post("/api/v2/session/")
        self.assertEqual(response.status_code, 201)
        payload = response.json()
        self.user_id = payload["user_id"]
        self.token = payload["access_token"]
        self.headers = {"HTTP_AUTHORIZATION": f"Bearer {self.token}"}
        self.user = AppUser.objects.get(pk=self.user_id)

    def _create_email_verified_user(self):
        self.user.email = "creator@example.com"
        self.user.email_verified = True
        self.user.save(update_fields=["email", "email_verified"])

    def test_guest_session_uses_separate_hashed_bearer_token(self):
        self.assertNotEqual(self.user_id, self.token)
        self.assertNotEqual(self.user.auth_token_hash, self.token)
        self.assertEqual(
            self.client.get("/api/v2/profile/").status_code,
            401,
        )
        response = self.client.get("/api/v2/profile/", **self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["profile"]["user_id"], self.user_id)
        self.assertFalse(response.json()["profile"]["can_upload"])

    def test_profile_email_verification_enables_upload(self):
        import re
        from django.core import mail

        response = self.client.patch(
            "/api/v2/profile/",
            data='{"first_name":"Ali","last_name":"Aliyev","email":"Creator@example.com","phone":"+998901234567"}',
            content_type="application/json",
            **self.headers,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["profile"]["email"], "creator@example.com")
        self.assertFalse(response.json()["profile"]["can_upload"])

        response = self.client.post("/api/v2/profile/email/send/", **self.headers)
        self.assertEqual(response.status_code, 200)
        code = re.search(r"\b\d{6}\b", mail.outbox[0].body).group()
        response = self.client.post(
            "/api/v2/profile/email/verify/",
            data=json.dumps({"code": code}),
            content_type="application/json",
            **self.headers,
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["profile"]["can_upload"])

    @override_settings(REQUIRE_EMAIL_VERIFICATION=False)
    def test_upload_allowed_without_verification_when_flag_off(self):
        self.assertTrue(self.client.get("/api/v2/profile/", **self.headers).json()["profile"]["can_upload"])
        request = {"filename": "lesson.mp4", "size_bytes": 100, "title": "Lesson"}
        with patch("videos.mobile_api.r2.presign_put", return_value="https://r2.example/upload"):
            response = self.client.post(
                "/api/v2/videos/upload/",
                data=json.dumps(request),
                content_type="application/json",
                **self.headers,
            )
        self.assertEqual(response.status_code, 201)

    @override_settings(REQUIRE_EMAIL_VERIFICATION=False)
    def test_upload_stores_shorts_choice(self):
        def upload(extra):
            body = {"filename": "clip.mp4", "size_bytes": 100, **extra}
            with patch("videos.mobile_api.r2.presign_put", return_value="https://r2.example/u"):
                return self.client.post(
                    "/api/v2/videos/upload/",
                    data=json.dumps(body),
                    content_type="application/json",
                    **self.headers,
                )

        for value in (True, False, None):
            response = upload({"is_short": value})
            self.assertEqual(response.status_code, 201)
            uid = response.json()["video"]["uid"]
            self.assertEqual(Video.objects.get(uid=uid).short_preference, value)
        self.assertIsNone(Video.objects.get(uid=upload({}).json()["video"]["uid"]).short_preference)
        self.assertEqual(upload({"is_short": "yes"}).status_code, 400)

    def test_email_verification_is_throttled_and_limited(self):
        self.user.email = "creator@example.com"
        self.user.save(update_fields=["email"])
        self.assertEqual(
            self.client.post("/api/v2/profile/email/send/", **self.headers).status_code,
            200,
        )
        self.assertEqual(
            self.client.post("/api/v2/profile/email/send/", **self.headers).status_code,
            429,
        )

    def test_feed_search_shorts_and_visibility(self):
        public = Video.objects.create(title="Cooking lesson", status="ready", category="Food")
        short = Video.objects.create(title="Quick recipe", status="ready", is_short=True)
        Video.objects.create(title="Hidden cooking", status="ready", visibility="unlisted")
        Video.objects.create(title="Not ready", status="processing")

        response = self.client.get("/api/v2/feed/?kind=home&q=cooking", **self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item["uid"] for item in response.json()["results"]], [public.uid])

        response = self.client.get("/api/v2/feed/?kind=shorts", **self.headers)
        self.assertEqual([item["uid"] for item in response.json()["results"]], [short.uid])

    def test_watch_history_counts_first_view_only_and_tracks_progress(self):
        video = Video.objects.create(title="Watched", status="ready", duration_seconds=42)
        path = f"/api/v2/videos/{video.uid}/watch/"
        response = self.client.post(
            path,
            data='{"progress_seconds":12}',
            content_type="application/json",
            **self.headers,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["view_count"], 1)
        self.client.post(
            path,
            data='{"progress_seconds":80}',
            content_type="application/json",
            **self.headers,
        )
        video.refresh_from_db()
        self.assertEqual(video.view_count, 1)
        self.assertEqual(WatchHistory.objects.get(user=self.user, video=video).progress_seconds, 42)
        history = self.client.get("/api/v2/history/", **self.headers)
        self.assertEqual(history.json()["results"][0]["video"]["uid"], video.uid)

    def test_likes_are_idempotent_and_user_scoped(self):
        video = Video.objects.create(title="Liked", status="ready")
        path = f"/api/v2/videos/{video.uid}/like/"
        self.assertEqual(self.client.post(path, **self.headers).json(), {"liked": True, "like_count": 1})
        self.assertEqual(self.client.post(path, **self.headers).json(), {"liked": True, "like_count": 1})
        self.assertEqual(self.client.delete(path, **self.headers).json(), {"liked": False, "like_count": 0})
        self.assertFalse(VideoLike.objects.filter(user=self.user, video=video).exists())

    def test_upload_requires_verified_email_and_checks_declared_size(self):
        request = {
            "filename": "lesson.mp4",
            "size_bytes": 100,
            "title": "Lesson",
            "description": "Description",
            "tags": ["learning", "video"],
            "category": "Education",
            "language": "uz",
        }
        response = self.client.post(
            "/api/v2/videos/upload/",
            data=json.dumps(request),
            content_type="application/json",
            **self.headers,
        )
        self.assertEqual(response.status_code, 403)

        self._create_email_verified_user()
        with patch("videos.mobile_api.r2.presign_put", return_value="https://r2.example/upload"):
            response = self.client.post(
                "/api/v2/videos/upload/",
                data=json.dumps(request),
                content_type="application/json",
                **self.headers,
            )
        self.assertEqual(response.status_code, 201)
        video = Video.objects.get(uid=response.json()["video"]["uid"])
        self.assertEqual(video.owner, self.user)
        self.assertEqual(video.tags, ["learning", "video"])
        self.assertEqual(response.json()["upload"]["url"], "https://r2.example/upload")

        request["size_bytes"] = 1024 * 1024 + 1
        response = self.client.post(
            "/api/v2/videos/upload/",
            data=json.dumps(request),
            content_type="application/json",
            **self.headers,
        )
        self.assertEqual(response.status_code, 413)

    def test_upload_processing_is_owner_scoped_and_checks_actual_size(self):
        self._create_email_verified_user()
        video = Video.objects.create(
            owner=self.user,
            title="Owned video",
            source_key="sources/owner/video.mp4",
        )
        with patch("videos.mobile_api.r2.object_size", return_value=101), patch(
            "videos.mobile_api.services.process_in_background", return_value=True
        ) as process:
            response = self.client.post(f"/api/v2/videos/{video.uid}/process/", **self.headers)
        self.assertEqual(response.status_code, 202)
        process.assert_called_once_with(video.pk)

        other_video = Video.objects.create(title="Not owned", source_key="sources/other/video.mp4")
        response = self.client.post(f"/api/v2/videos/{other_video.uid}/process/", **self.headers)
        self.assertEqual(response.status_code, 404)

        with patch("videos.mobile_api.r2.object_size", return_value=1024 * 1024 + 1), patch(
            "videos.mobile_api.r2.delete"
        ):
            response = self.client.post(f"/api/v2/videos/{video.uid}/process/", **self.headers)
        self.assertEqual(response.status_code, 413)


class MediaDetailsTests(TestCase):
    @patch(
        "videos.services.subprocess.run",
        return_value=MagicMock(
            returncode=0,
            stdout='{"streams":[{"width":720,"height":1280}],"format":{"duration":"60"}}',
            stderr="",
        ),
    )
    def test_portrait_video_at_sixty_seconds_is_classified_as_short(self, run):
        self.assertEqual(services.media_details("clip.mp4"), (60.0, True))
        self.assertIn("-show_entries", run.call_args.args[0])

    @patch(
        "videos.services.subprocess.run",
        return_value=MagicMock(
            returncode=0,
            stdout='{"streams":[{"width":1280,"height":720}],"format":{"duration":"20"}}',
            stderr="",
        ),
    )
    def test_landscape_video_is_not_classified_as_short(self, run):
        self.assertEqual(services.media_details("clip.mp4"), (20.0, False))


    def test_probe_requests_rotation_of_phone_videos(self):
        with patch(
            "videos.services.subprocess.run",
            return_value=MagicMock(
                returncode=0,
                stdout='{"streams":[{"width":1920,"height":1080,"side_data_list":[{"rotation":-90}]}],'
                '"format":{"duration":"30"}}',
                stderr="",
            ),
        ) as run:
            self.assertEqual(services.media_details("phone.mp4"), (30.0, True))
        entries = run.call_args.args[0][run.call_args.args[0].index("-show_entries") + 1]
        self.assertIn("stream_side_data=rotation", entries)

    @skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg kerak")
    def test_real_rotated_phone_video_is_portrait(self):
        import subprocess
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            plain, rotated = f"{tmp}/plain.mp4", f"{tmp}/rotated.mp4"
            subprocess.run(
                ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=10",
                 "-t", "1", "-pix_fmt", "yuv420p", plain],
                check=True,
            )
            subprocess.run(
                ["ffmpeg", "-v", "error", "-y", "-display_rotation", "90", "-i", plain, "-c", "copy", rotated],
                check=True,
            )
            with override_settings(FFPROBE_BIN="ffprobe"):
                duration, portrait = services.media_details(rotated)
        self.assertTrue(portrait)
        self.assertLess(duration, 2)


class ClassifyShortTests(TestCase):
    def test_automatic_needs_portrait_and_sixty_seconds(self):
        video = Video(short_preference=None)
        self.assertTrue(services.classify_short(video, 60, True))
        self.assertFalse(services.classify_short(video, 61, True))
        self.assertFalse(services.classify_short(video, 30, False))

    def test_uploader_choice_wins(self):
        self.assertTrue(services.classify_short(Video(short_preference=True), 30, False))
        self.assertTrue(services.classify_short(Video(short_preference=True), 180, False))
        self.assertFalse(services.classify_short(Video(short_preference=True), 181, True))
        self.assertFalse(services.classify_short(Video(short_preference=False), 20, True))


class BackfillMediaTests(TestCase):
    """Eski (asl fayli o'chirilgan) videolar uchun davomiylik va muqovani tiklash."""

    def setUp(self):
        import tempfile

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        ov = override_settings(MEDIA_ROOT=self.tmp.name, HLS_WORK_DIR=self.tmp.name + "/hls")
        ov.enable()
        self.addCleanup(ov.disable)
        self.account = Account.objects.create(username="backfillnode", api_token="tok")
        tools = patch.object(services, "_tool_available", return_value=True)
        tools.start()
        self.addCleanup(tools.stop)

    def _video(self, durations=(4.0, 4.0, 2.5), **kwargs):
        video = Video.objects.create(title="Eski video", status="ready", **kwargs)
        for i, d in enumerate(durations):
            Segment.objects.create(
                video=video, index=i, filename=f"seg_{i:05d}.ts", duration=d,
                size=1000, account=self.account, uploaded=True,
            )
        return video

    def _stream(self, width, height):
        return ({"codec_type": "video", "width": width, "height": height}, None)

    def test_duration_is_sum_of_segments_and_thumbnail_uses_first_segment(self):
        video = self._video()
        with patch.object(services, "probe", return_value=self._stream(1280, 720)) as probe, \
                patch.object(services, "generate_thumbnail") as thumb:
            changed = services.backfill_media(video)
        video.refresh_from_db()
        self.assertAlmostEqual(video.duration_seconds, 10.5)
        self.assertFalse(video.is_short)
        first_url = f"{self.account.base_url}/hls/{video.uid}/seg_00000.ts"
        probe.assert_called_once_with(first_url)
        thumb.assert_called_once_with(video, source=first_url, seek=1.0)
        self.assertEqual(changed, ["duration_seconds", "is_short", "thumbnail"])

    def test_short_portrait_video_is_marked_short(self):
        video = self._video(durations=(4.0, 4.0))
        with patch.object(services, "probe", return_value=self._stream(720, 1280)), \
                patch.object(services, "generate_thumbnail"):
            services.backfill_media(video)
        video.refresh_from_db()
        self.assertTrue(video.is_short)

    def test_rotated_phone_video_counts_as_portrait(self):
        video = self._video(durations=(5.0,))
        stream = {"codec_type": "video", "width": 1920, "height": 1080,
                  "side_data_list": [{"rotation": -90}]}
        with patch.object(services, "probe", return_value=(stream, None)), \
                patch.object(services, "generate_thumbnail"):
            services.backfill_media(video)
        video.refresh_from_db()
        self.assertTrue(video.is_short)

    def test_existing_values_are_kept(self):
        video = self._video(duration_seconds=99.0, thumbnail_key="thumbnails/x.jpg")
        with patch.object(services, "probe") as probe, \
                patch.object(services, "generate_thumbnail") as thumb:
            changed = services.backfill_media(video)
        self.assertEqual(changed, [])
        probe.assert_not_called()
        thumb.assert_not_called()

    def test_short_first_segment_seeks_to_its_middle(self):
        video = self._video(durations=(0.8, 4.0), duration_seconds=4.8)
        with patch.object(services, "generate_thumbnail") as thumb:
            services.backfill_media(video)
        self.assertEqual(thumb.call_args.kwargs["seek"], 0.4)

    def test_not_ready_video_is_rejected(self):
        video = self._video()
        video.status = "processing"
        video.save(update_fields=["status"])
        with self.assertRaises(services.ProcessError):
            services.backfill_media(video)

    def test_command_dry_run_changes_nothing(self):
        from io import StringIO

        from django.core.management import call_command

        video = self._video()
        out = StringIO()
        with patch.object(services, "probe") as probe:
            call_command("backfill_media", "--dry-run", stdout=out)
        self.assertIn(video.uid, out.getvalue())
        self.assertIn("davomiylik, muqova", out.getvalue())
        probe.assert_not_called()
        video.refresh_from_db()
        self.assertIsNone(video.duration_seconds)

    def test_command_skips_complete_videos_and_reports_errors(self):
        from io import StringIO

        from django.core.management import call_command

        self._video(duration_seconds=5.0, thumbnail_key="thumbnails/done.jpg")
        broken = self._video()
        out, err = StringIO(), StringIO()
        with patch.object(services, "probe", side_effect=services.ProcessError("node javob bermadi")):
            call_command("backfill_media", stdout=out, stderr=err)
        self.assertIn(broken.uid, err.getvalue())
        self.assertIn("0 ta to'ldirildi, 1 ta xato", out.getvalue())

    def test_without_ffmpeg_only_duration_is_filled(self):
        video = self._video()
        with patch.object(services, "_tool_available", return_value=False), \
                patch.object(services, "probe") as probe, \
                patch.object(services, "generate_thumbnail") as thumb:
            changed = services.backfill_media(video)
        video.refresh_from_db()
        self.assertAlmostEqual(video.duration_seconds, 10.5)
        self.assertEqual(changed, ["duration_seconds"])
        probe.assert_not_called()
        thumb.assert_not_called()


class _SyncThread:
    def __init__(self, target, daemon=None):
        self.target = target

    def start(self):
        self.target()


@override_settings(AUTO_BACKFILL_MEDIA=True)
class BackfillInBackgroundTests(BackfillMediaTests.__base__):
    def setUp(self):
        self.account = Account.objects.create(username="autonode", api_token="tok")
        services._backfill_failed.clear()
        self.addCleanup(services._backfill_failed.clear)
        for target, value in (
            (services.threading, ("Thread", _SyncThread)),
            (services, ("close_old_connections", lambda: None)),
        ):
            p = patch.object(target, value[0], value[1])
            p.start()
            self.addCleanup(p.stop)

    def _video(self, **kwargs):
        video = Video.objects.create(title="Eski", status="ready", **kwargs)
        Segment.objects.create(
            video=video, index=0, filename="seg_00000.ts", duration=6.0,
            size=1, account=self.account, uploaded=True,
        )
        return video

    def test_runs_for_incomplete_videos_only(self):
        old = self._video()
        self._video(duration_seconds=3.0, thumbnail_key="thumbnails/ok.jpg")
        with patch.object(services, "backfill_media") as backfill:
            started = services.backfill_in_background(list(Video.objects.all()))
        self.assertEqual(started, 1)
        self.assertEqual(backfill.call_args.args[0].pk, old.pk)

    def test_failed_video_waits_before_retry(self):
        video = self._video()
        with patch.object(services, "backfill_media", side_effect=services.ProcessError("x")), \
                patch("traceback.print_exc"):
            self.assertEqual(services.backfill_in_background([video]), 1)
            self.assertEqual(services.backfill_in_background([video]), 0)

    @override_settings(AUTO_BACKFILL_MEDIA=False)
    def test_can_be_disabled(self):
        with patch.object(services, "backfill_media") as backfill:
            self.assertEqual(services.backfill_in_background([self._video()]), 0)
        backfill.assert_not_called()


class _SyncNotifyThread:
    def __init__(self, target, daemon=None):
        self.target = target

    def start(self):
        self.target()


class NotifyTests(TestCase):
    def setUp(self):
        self.config = NotificationSettings.load()
        self.config.bot_token = "123:abc"
        self.config.chat_id = "555"
        self.config.save()
        p = patch("videos.notify.threading.Thread", _SyncNotifyThread)
        p.start()
        self.addCleanup(p.stop)
        self.account = Account.objects.create(username="node7", api_token="t", quota_mb=500)

    def _ok(self):
        return MagicMock(json=MagicMock(return_value={"ok": True}), status_code=200)

    def test_new_server_message_goes_to_configured_chat(self):
        from videos import notify

        with patch("videos.notify.requests.post", return_value=self._ok()) as post:
            notify.server_created(self.account, "joy yetmadi")
        url = post.call_args.args[0]
        body = post.call_args.kwargs["json"]
        self.assertIn("bot123:abc/sendMessage", url)
        self.assertEqual(body["chat_id"], "555")
        self.assertIn("node7", body["text"])
        self.assertIn("joy yetmadi", body["text"])

    def test_disabled_or_unconfigured_sends_nothing(self):
        from videos import notify

        self.config.notify_new_server = False
        self.config.save()
        with patch("videos.notify.requests.post") as post:
            notify.server_created(self.account)
        post.assert_not_called()

        self.config.notify_new_server = True
        self.config.bot_token = ""
        self.config.save()
        with override_settings(TELEGRAM_BOT_TOKEN=""), patch("videos.notify.requests.post") as post:
            notify.server_created(self.account)
        post.assert_not_called()

    def test_telegram_failure_never_raises(self):
        from videos import notify

        with patch("videos.notify.requests.post", side_effect=notify.requests.ConnectionError()):
            notify.server_failed(RuntimeError("PA javob bermadi"))

    def test_provision_account_reports_success_and_failure(self):
        with patch.object(pa_provisioner, "_create_account", return_value=self.account), \
                patch("videos.notify.server_created") as created:
            pa_provisioner.provision_account(reason="test")
        created.assert_called_once_with(self.account, "test")

        with patch.object(pa_provisioner, "_create_account", side_effect=pa_provisioner.ProvisionError("x")), \
                patch("videos.notify.server_failed") as failed:
            with self.assertRaises(pa_provisioner.ProvisionError):
                pa_provisioner.provision_account(reason="test")
        self.assertEqual(failed.call_args.args[1], "test")

    def test_admin_settings_page_and_test_button(self):
        from django.contrib.auth import get_user_model

        get_user_model().objects.create_superuser("admin", "a@example.com", "pw")
        self.client.login(username="admin", password="pw")
        response = self.client.get("/admin/videos/notificationsettings/")
        self.assertRedirects(response, f"/admin/videos/notificationsettings/{self.config.pk}/change/")
        page = self.client.get(f"/admin/videos/notificationsettings/{self.config.pk}/change/")
        self.assertContains(page, "Test xabar yuborish")
        with patch("videos.notify.requests.post", return_value=self._ok()) as post:
            self.client.get("/admin/videos/notificationsettings/test/")
        post.assert_called_once()


class UploadCleanupTests(TestCase):
    def setUp(self):
        self.user = AppUser.objects.create()
        patches = [
            patch.object(services.r2, "enabled", return_value=True),
            patch.object(services.r2, "delete"),
        ]
        self.r2_delete = patches[1].start()
        patches[0].start()
        for p in patches:
            self.addCleanup(p.stop)

    def _video(self, hours_ago, **kw):
        video = Video.objects.create(title="v", owner=self.user, source_key=f"sources/{hours_ago}.mp4", **kw)
        Video.objects.filter(pk=video.pk).update(created_at=timezone.now() - timedelta(hours=hours_ago))
        return video

    def test_only_old_unprocessed_mobile_uploads_are_removed(self):
        old = self._video(3)
        fresh = self._video(0.5)
        ready = self._video(5, status="ready")
        admin_upload = Video.objects.create(title="admin", source_key="sources/admin.mp4")
        Video.objects.filter(pk=admin_upload.pk).update(created_at=timezone.now() - timedelta(days=1))

        removed, failed = services.cleanup_abandoned_uploads()

        self.assertEqual((removed, failed), (1, 0))
        self.r2_delete.assert_called_once_with(old.source_key)
        self.assertFalse(Video.objects.filter(pk=old.pk).exists())
        for kept in (fresh, ready, admin_upload):
            self.assertTrue(Video.objects.filter(pk=kept.pk).exists())

    def test_r2_error_keeps_record_for_next_try(self):
        video = self._video(3)
        self.r2_delete.side_effect = r2.R2Error("503")
        self.assertEqual(services.cleanup_abandoned_uploads(), (0, 1))
        self.assertTrue(Video.objects.filter(pk=video.pk).exists())

    def test_owner_can_cancel_unprocessed_upload(self):
        response = self.client.post("/api/v2/session/")
        headers = {"HTTP_AUTHORIZATION": f"Bearer {response.json()['access_token']}"}
        owner = AppUser.objects.get(pk=response.json()["user_id"])
        mine = Video.objects.create(title="m", owner=owner, source_key="sources/m.mp4")
        other = Video.objects.create(title="o", owner=self.user, source_key="sources/o.mp4")
        done = Video.objects.create(title="d", owner=owner, status="ready")

        self.assertEqual(self.client.delete(f"/api/v2/videos/{mine.uid}/", **headers).status_code, 200)
        self.r2_delete.assert_called_once_with("sources/m.mp4")
        self.assertFalse(Video.objects.filter(pk=mine.pk).exists())
        self.assertEqual(self.client.delete(f"/api/v2/videos/{other.uid}/", **headers).status_code, 404)
        self.assertEqual(self.client.delete(f"/api/v2/videos/{done.uid}/", **headers).status_code, 409)


class AutoProvisionScheduleTests(TestCase):
    def setUp(self):
        from videos import scheduler

        self.scheduler = scheduler
        self.config = AutoProvisionSettings.load()
        self.config.enabled = True
        self.config.interval_minutes = 120
        self.config.quota_mb = 300
        self.config.save()
        p = patch.object(pa_provisioner, "provision_accounts_in_background")
        self.provision = p.start()
        self.provision.return_value = MagicMock(pk=7)
        self.addCleanup(p.stop)

    def test_disabled_does_nothing(self):
        self.config.enabled = False
        self.config.save()
        self.assertIsNone(self.scheduler.tick())
        self.provision.assert_not_called()

    def test_runs_then_waits_for_interval(self):
        now = timezone.now()
        self.scheduler.tick(now)
        self.provision.assert_called_once()
        kwargs = self.provision.call_args.kwargs
        self.assertEqual((kwargs["count"], kwargs["quota_mb"]), (1, 300))
        self.assertIn("har 2 soatda", kwargs["reason"])
        self.config.refresh_from_db()
        self.assertEqual(self.config.last_run_at, now)
        self.assertIn("#7", self.config.last_result)

        self.scheduler.tick(now + timedelta(hours=1, minutes=59))
        self.assertEqual(self.provision.call_count, 1)
        self.scheduler.tick(now + timedelta(hours=2))
        self.assertEqual(self.provision.call_count, 2)

    def test_second_process_cannot_claim_same_slot(self):
        now = timezone.now()
        stale = AutoProvisionSettings.load()  # boshqa jarayon ko'rgan eski holat
        self.scheduler.tick(now)
        with patch.object(AutoProvisionSettings, "load", return_value=stale):
            self.scheduler.tick(now)
        self.assertEqual(self.provision.call_count, 1)

    def test_stops_at_account_limit(self):
        self.config.max_accounts = 1
        self.config.save()
        Account.objects.create(username="auto1", api_token="t", auto_created=True)
        self.scheduler.tick()
        self.provision.assert_not_called()
        self.config.refresh_from_db()
        self.assertIn("Limitga yetildi", self.config.last_result)

    def test_admin_page(self):
        from django.contrib.auth import get_user_model

        get_user_model().objects.create_superuser("admin", "a@example.com", "pw")
        self.client.login(username="admin", password="pw")
        response = self.client.get("/admin/videos/autoprovisionsettings/")
        self.assertRedirects(response, f"/admin/videos/autoprovisionsettings/{self.config.pk}/change/")
        page = self.client.get(f"/admin/videos/autoprovisionsettings/{self.config.pk}/change/")
        self.assertContains(page, "Har necha daqiqada")
        self.assertContains(page, "1 daqiqa ichida")


class OwnerProcessingProgressTests(TestCase):
    def test_owner_sees_progress_others_get_404(self):
        response = self.client.post("/api/v2/session/")
        headers = {"HTTP_AUTHORIZATION": f"Bearer {response.json()['access_token']}"}
        owner = AppUser.objects.get(pk=response.json()["user_id"])
        account = Account.objects.create(username="pnode", api_token="t")
        video = Video.objects.create(title="hovli", owner=owner, status="processing")
        for i in range(4):
            Segment.objects.create(
                video=video, index=i, filename=f"seg_{i:05d}.ts", duration=10,
                size=1, account=account, uploaded=i < 3,
            )

        data = self.client.get(f"/api/v2/videos/{video.uid}/", **headers).json()["video"]
        self.assertEqual(data["status"], "processing")
        self.assertEqual(data["processing"], {"done": 3, "total": 4})

        other = self.client.post("/api/v2/session/").json()["access_token"]
        self.assertEqual(
            self.client.get(f"/api/v2/videos/{video.uid}/", HTTP_AUTHORIZATION=f"Bearer {other}").status_code,
            404,
        )


class ModerationTests(TestCase):
    def _user(self):
        response = self.client.post("/api/v2/session/").json()
        return AppUser.objects.get(pk=response["user_id"]), {
            "HTTP_AUTHORIZATION": f"Bearer {response['access_token']}"
        }

    def test_pending_video_hidden_from_feed_but_visible_to_owner(self):
        owner, owner_headers = self._user()
        _, other_headers = self._user()
        video = Video.objects.create(title="Yangi", owner=owner, status="ready", moderation="pending")

        feed = self.client.get("/api/v2/feed/", **other_headers).json()
        self.assertNotIn(video.uid, [v["uid"] for v in feed["results"]])
        self.assertEqual(self.client.get(f"/api/v2/videos/{video.uid}/", **other_headers).status_code, 404)
        self.assertEqual(self.client.get(f"/watch/{video.uid}/").status_code, 404)

        mine = self.client.get(f"/api/v2/videos/{video.uid}/", **owner_headers).json()["video"]
        self.assertEqual(mine["moderation"], "pending")

        video.moderation = "approved"
        video.save(update_fields=["moderation"])
        feed = self.client.get("/api/v2/feed/", **other_headers).json()
        self.assertIn(video.uid, [v["uid"] for v in feed["results"]])

    def test_signed_preview_opens_pending_watch_page(self):
        from videos import telegram_bot

        video = Video.objects.create(title="Preview", status="ready", moderation="pending")
        with override_settings(MANAGER_PUBLIC_URL="https://m.example"):
            url = telegram_bot.preview_url(video)
        self.assertTrue(url.startswith(f"https://m.example/watch/{video.uid}/?preview="))
        token = url.split("preview=")[1]
        self.assertEqual(self.client.get(f"/watch/{video.uid}/?preview={token}").status_code, 200)
        self.assertEqual(self.client.get(f"/watch/{video.uid}/?preview=bad").status_code, 404)
        other = Video.objects.create(title="Boshqa", status="ready", moderation="pending")
        self.assertEqual(self.client.get(f"/watch/{other.uid}/?preview={token}").status_code, 404)

    @override_settings(TELEGRAM_BOT_TOKEN="bot-token")
    @patch("videos.telegram_bot.send_moderation_request")
    def test_ready_pending_video_is_sent_for_approval(self, mock_send):
        video = Video.objects.create(title="Tayyor", moderation="pending", status="ready")
        services._notify_admins(video)
        mock_send.assert_called_once_with(video)
        mock_send.reset_mock()
        approved = Video.objects.create(title="Eski", status="ready")
        services._notify_admins(approved)
        mock_send.assert_not_called()

    def test_upload_is_pending_when_moderation_enabled(self):
        owner, headers = self._user()
        with patch("videos.mobile_api.r2.enabled", return_value=True), patch(
            "videos.mobile_api.r2.presign_put", return_value="https://r2/put"
        ), override_settings(PROCESSING_ENABLED=True, REQUIRE_EMAIL_VERIFICATION=False):
            resp = self.client.post(
                "/api/v2/videos/upload/",
                data={"filename": "a.mp4", "size_bytes": 10, "title": "A"},
                content_type="application/json",
                **headers,
            )
            self.assertEqual(resp.status_code, 201, resp.content)
            self.assertEqual(resp.json()["video"]["moderation"], "pending")

            config = NotificationSettings.load()
            config.moderation_enabled = False
            config.save()
            resp = self.client.post(
                "/api/v2/videos/upload/",
                data={"filename": "b.mp4", "size_bytes": 10, "title": "B"},
                content_type="application/json",
                **headers,
            )
            self.assertEqual(resp.json()["video"]["moderation"], "approved")


@override_settings(TELEGRAM_BOT_TOKEN="bot-token", TELEGRAM_ADMIN_ID=None)
class AdminBotTests(TestCase):
    ADMIN = 777

    def setUp(self):
        config = NotificationSettings.load()
        config.admin_ids = f"{self.ADMIN}, 888"
        config.save()

    def _callback(self, data, message=None):
        return {
            "id": "cb1",
            "from": {"id": self.ADMIN, "first_name": "Ali"},
            "data": data,
            "message": message or {"message_id": 5, "chat": {"id": self.ADMIN}, "text": "karta"},
        }

    def test_admin_ids_come_from_admin_panel(self):
        from videos import telegram_bot

        self.assertTrue(telegram_bot.is_admin(self.ADMIN))
        self.assertTrue(telegram_bot.is_admin(888))
        self.assertFalse(telegram_bot.is_admin(999))

    @patch("videos.telegram_bot.send_message")
    def test_id_command_answers_anyone(self, mock_send):
        from videos import telegram_bot

        telegram_bot.handle_message(MagicMock(), {"from": {"id": 999}, "chat": {"id": 999, "type": "private"}, "text": "/id"})
        self.assertIn("999", mock_send.call_args.args[1])

    @patch("videos.telegram_bot._api_request")
    def test_approve_and_reject_callbacks(self, mock_api):
        from videos import telegram_bot

        video = Video.objects.create(title="V", status="ready", moderation="pending")
        telegram_bot.handle_callback(self._callback(f"mod:ok:{video.uid}"))
        video.refresh_from_db()
        self.assertEqual(video.moderation, "approved")
        methods = [c.args[0] for c in mock_api.call_args_list]
        self.assertIn("answerCallbackQuery", methods)
        self.assertIn("editMessageText", methods)

        telegram_bot.handle_callback(self._callback(f"mod:no:{video.uid}"))
        video.refresh_from_db()
        self.assertEqual(video.moderation, "rejected")

    @patch("videos.telegram_bot._api_request")
    def test_cannot_approve_before_ready(self, mock_api):
        from videos import telegram_bot

        video = Video.objects.create(title="V", status="processing", moderation="pending")
        telegram_bot.handle_callback(self._callback(f"mod:ok:{video.uid}"))
        video.refresh_from_db()
        self.assertEqual(video.moderation, "pending")

    @patch("videos.telegram_bot._api_request")
    def test_non_admin_callback_is_refused(self, mock_api):
        from videos import telegram_bot

        video = Video.objects.create(title="V", status="ready", moderation="pending")
        cb = self._callback(f"mod:ok:{video.uid}")
        cb["from"]["id"] = 999
        telegram_bot.handle_callback(cb)
        video.refresh_from_db()
        self.assertEqual(video.moderation, "pending")

    @patch("videos.telegram_bot.send_message")
    @patch("videos.telegram_bot._api_request")
    @patch("videos.services.remove_from_nodes")
    def test_delete_callback_removes_video(self, mock_remove, mock_api, mock_send):
        from videos import telegram_bot

        video = Video.objects.create(title="O'chadi", status="ready")
        telegram_bot._delete_and_report(self.ADMIN, video.uid)
        mock_remove.assert_called_once()
        self.assertFalse(Video.objects.filter(pk=video.pk).exists())
        self.assertIn("O'chirildi", mock_send.call_args.args[1])

    @patch("videos.telegram_bot._api_request")
    def test_schedule_callbacks_change_settings(self, mock_api):
        from videos import telegram_bot

        telegram_bot.handle_callback(self._callback("sch:on"))
        telegram_bot.handle_callback(self._callback("sch:int:360"))
        config = AutoProvisionSettings.load()
        self.assertTrue(config.enabled)
        self.assertEqual(config.interval_minutes, 360)

    @patch("videos.telegram_bot._api_request")
    @patch("videos.telegram_bot.start_new_servers")
    def test_new_server_callback_starts_provisioning(self, mock_start, mock_api):
        from videos import telegram_bot

        mock_start.return_value = MagicMock(pk=3)
        telegram_bot.handle_callback(self._callback("srv:new:2"))
        mock_start.assert_called_once_with(2, "Ali")

    def test_status_and_servers_text(self):
        from videos import telegram_bot

        acc = Account.objects.create(username="node1", api_token="t", quota_mb=100)
        video = Video.objects.create(title="V", status="ready")
        Segment.objects.create(video=video, index=0, filename="a.ts", duration=1, size=30 * 1024 * 1024, account=acc, uploaded=True)
        status = telegram_bot.status_text()
        self.assertIn("1 faol / 1 jami", status)
        self.assertIn("70 MB", status)
        self.assertIn("node1 — 30/100 MB", telegram_bot.servers_text())

    @patch("videos.telegram_bot.send_message")
    @patch("videos.telegram_bot._api_request")
    @patch("videos.cronjob_service.list_remote_jobs", return_value=[{"jobId": 1}])
    def test_addcron_validates_and_saves_key(self, mock_list, mock_api, mock_send):
        from videos import telegram_bot

        msg = {
            "message_id": 9,
            "from": {"id": self.ADMIN},
            "chat": {"id": self.ADMIN, "type": "private"},
            "text": "/addcron abcdefghijklmnop Asosiy",
        }
        telegram_bot.handle_message(MagicMock(), msg)
        acc = CronJobAccount.objects.get()
        self.assertEqual(acc.api_key, "abcdefghijklmnop")
        self.assertEqual(acc.name, "Asosiy")
        mock_api.assert_any_call("deleteMessage", {"chat_id": self.ADMIN, "message_id": 9})

        mock_list.side_effect = cronjob_service.CronJobError("401")
        telegram_bot.handle_message(MagicMock(), {**msg, "text": "/addcron zzzzzzzzzzzzzz"})
        self.assertEqual(CronJobAccount.objects.count(), 1)
        self.assertIn("qabul qilmadi", mock_send.call_args.args[1])


class AdminBotFlowTests(TestCase):
    """Qulay boshqaruv: bo'limlar joyida almashadi, bot kerakli qiymatni o'zi so'raydi."""

    ADMIN = 777

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        config = NotificationSettings.load()
        config.admin_ids = str(self.ADMIN)
        config.save()

    def _msg(self, text, message_id=1):
        return {"message_id": message_id, "from": {"id": self.ADMIN}, "chat": {"id": self.ADMIN, "type": "private"}, "text": text}

    def _callback(self, data, message=None):
        return {
            "id": "cb",
            "from": {"id": self.ADMIN, "first_name": "Ali"},
            "data": data,
            "message": message or {"message_id": 5, "chat": {"id": self.ADMIN}, "text": "eski"},
        }

    @patch("videos.telegram_bot.send_message")
    def test_menu_buttons_open_sections(self, mock_send):
        from videos import telegram_bot

        telegram_bot.handle_message(MagicMock(), self._msg(telegram_bot.BTN_WORKERS))
        self.assertIn("Workerlar", mock_send.call_args.args[1])
        telegram_bot.handle_message(MagicMock(), self._msg("⏳ Tasdiq kutayotganlar"))  # eski tugma
        self.assertIn("Tasdiq kutayotgan video yoki musiqa yo'q", mock_send.call_args.args[1])

    @patch("videos.telegram_bot.send_message")
    @patch("videos.telegram_bot._api_request")
    def test_new_worker_is_asked_by_name_and_token_sent_once(self, mock_api, mock_send):
        from videos import telegram_bot

        telegram_bot.handle_callback(self._callback("ask:worker"))
        self.assertIn("nomini yuboring", mock_send.call_args.args[1])

        telegram_bot.handle_message(MagicMock(), self._msg("bad name!"))
        self.assertIn("2–40 belgi", mock_send.call_args.args[1])
        self.assertFalse(Worker.objects.exists())

        telegram_bot.handle_message(MagicMock(), self._msg("ali-render"))
        worker = Worker.objects.get()
        token_call = next(c for c in mock_send.call_args_list if c.kwargs.get("parse_mode") == "HTML")
        token = token_call.args[1].split("<code>")[1].split("</code>")[0]
        self.assertEqual(Worker.hash_token(token), worker.token_hash)

        # So'rov tugadi: keyingi matn yana worker yaratmaydi.
        telegram_bot.handle_message(MagicMock(), self._msg("boshqa"))
        self.assertEqual(Worker.objects.count(), 1)

    @patch("videos.telegram_bot._api_request")
    def test_worker_toggle_and_rotate(self, mock_api):
        from videos import telegram_bot

        worker, old = Worker.create_with_token("w1")
        telegram_bot.handle_callback(self._callback(f"wk:tog:{worker.pk}"))
        worker.refresh_from_db()
        self.assertFalse(worker.enabled)
        self.assertIn("editMessageText", [c.args[0] for c in mock_api.call_args_list])

        old_hash = worker.token_hash
        with patch("videos.telegram_bot.send_message") as mock_send:
            telegram_bot.handle_callback(self._callback(f"wk:rotok:{worker.pk}"))
        worker.refresh_from_db()
        self.assertNotEqual(worker.token_hash, old_hash)
        self.assertEqual(mock_send.call_args.kwargs.get("parse_mode"), "HTML")

    @patch("videos.telegram_bot.send_message")
    @patch("videos.telegram_bot._api_request")
    @patch("videos.cronjob_service.list_remote_jobs", return_value=[])
    def test_cron_key_is_asked_and_message_deleted(self, mock_list, mock_api, mock_send):
        from videos import telegram_bot

        telegram_bot.handle_callback(self._callback("ask:cron"))
        telegram_bot.handle_message(MagicMock(), self._msg("abcdefghijklmnop Zaxira", message_id=42))
        acc = CronJobAccount.objects.get()
        self.assertEqual((acc.api_key, acc.name), ("abcdefghijklmnop", "Zaxira"))
        mock_api.assert_any_call("deleteMessage", {"chat_id": self.ADMIN, "message_id": 42})

    @patch("videos.telegram_bot.send_message")
    @patch("videos.telegram_bot._api_request")
    def test_cancel_stops_waiting(self, mock_api, mock_send):
        from videos import telegram_bot

        telegram_bot.handle_callback(self._callback("ask:interval"))
        telegram_bot.handle_message(MagicMock(), self._msg("/cancel"))
        telegram_bot.handle_message(MagicMock(), self._msg("5"))
        self.assertNotEqual(AutoProvisionSettings.load().interval_minutes, 5)
        self.assertIn("tugmalardan", mock_send.call_args.args[1])

    def test_videos_view_filters_and_pages(self):
        from videos import telegram_bot

        for i in range(10):
            Video.objects.create(title=f"V{i}", status="error" if i < 2 else "ready", moderation="approved")
        text, markup = telegram_bot.videos_view("err", 0)
        self.assertIn("Xato (2 ta)", text)
        text, markup = telegram_bot.videos_view("all", 1)
        self.assertIn("2/2", [b["text"] for row in markup["inline_keyboard"] for b in row])
        self.assertIn("9. ", text)

    @patch("videos.telegram_bot.send_message")
    @patch("videos.telegram_bot._api_request")
    def test_moderation_offers_next_and_sends_it(self, mock_api, mock_send):
        from videos import telegram_bot

        first = Video.objects.create(title="A", status="ready", moderation="pending")
        Video.objects.create(title="B", status="ready", moderation="pending")
        telegram_bot.handle_callback(self._callback(f"mod:ok:{first.uid}"))
        edit = next(c for c in mock_api.call_args_list if c.args[0] == "editMessageText")
        buttons = [b.get("callback_data") for row in edit.args[1]["reply_markup"]["inline_keyboard"] for b in row]
        self.assertIn("mod:next", buttons)

        telegram_bot.handle_callback(self._callback("mod:next"))
        self.assertIn("B", mock_send.call_args.args[1])

    @patch("videos.telegram_bot._api_request")
    @patch("videos.services.process_in_background")
    def test_retry_only_for_failed_video(self, mock_process, mock_api):
        from videos import telegram_bot

        ok = Video.objects.create(title="ok", status="ready")
        telegram_bot.handle_callback(self._callback(f"vid:retry:{ok.uid}"))
        mock_process.assert_not_called()
        bad = Video.objects.create(title="bad", status="error")
        telegram_bot.handle_callback(self._callback(f"vid:retry:{bad.uid}"))
        mock_process.assert_called_once_with(bad.pk)


class ResumeAfterRestartTests(TestCase):
    """Deploy/qayta ishga tushishda o'lgan fon ishlov avtomatik davom etadi."""

    def setUp(self):
        self.video = Video.objects.create(title="Uzun video", status="processing", source_key="uploads/x.mp4")
        for i in range(3):
            Segment.objects.create(
                video=self.video, index=i, filename=f"seg_{i:05d}.ts", duration=10, size=100, uploaded=i < 2
            )

    def tearDown(self):
        services._orphans_checked = False

    def test_orphaned_processing_video_is_restarted(self):
        Video.objects.create(title="Tayyor", status="ready")
        with patch.object(services, "process_in_background", return_value=True) as start:
            self.assertEqual(services.resume_orphaned(), [self.video.pk])
        start.assert_called_once_with(self.video.pk)

    def test_new_video_with_segments_is_also_resumed(self):
        Video.objects.filter(pk=self.video.pk).update(status="new")
        Video.objects.create(title="Hali boshlanmagan", status="new")
        with patch.object(services, "process_in_background", return_value=True) as start:
            self.assertEqual(services.resume_orphaned(), [self.video.pk])

    def test_status_stays_processing_after_fresh_split(self):
        seen = []
        with (
            patch.object(services, "resplit_keeping_progress", return_value=False),
            patch.object(services, "remove_from_nodes", side_effect=lambda v: setattr(v, "status", "new")),
            patch.object(services, "split", side_effect=lambda v: seen.append(Video.objects.get(pk=v.pk).status)),
            patch.object(services, "generate_thumbnail"),
            patch.object(services, "allocate"),
            patch.object(services, "upload"),
            patch.object(services, "_notify_admins"),
        ):
            services.process_video(self.video.pk)
        self.assertEqual(seen, ["processing"])

    def test_orphan_check_runs_once_per_process(self):
        services._orphans_checked = False
        with patch.object(services.threading, "Thread") as thread:
            services.resume_orphaned_in_background(delay=0)
            services.resume_orphaned_in_background(delay=0)
        thread.assert_called_once()

    def test_lost_workdir_keeps_uploaded_segments(self):
        with (
            patch.object(services, "resplit_keeping_progress", return_value=True) as resplit,
            patch.object(services, "remove_from_nodes") as remove,
            patch.object(services, "split") as split,
            patch.object(services, "generate_thumbnail"),
            patch.object(services, "allocate"),
            patch.object(services, "upload") as upload,
            patch.object(services, "_notify_admins"),
        ):
            services.process_video(self.video.pk)
        resplit.assert_called_once()
        remove.assert_not_called()
        split.assert_not_called()
        upload.assert_called_once()
        self.assertEqual(self.video.segments.filter(uploaded=True).count(), 2)

    def test_mismatched_resplit_starts_over(self):
        fresh = [
            Segment(video=self.video, index=i, filename=f"seg_{i:05d}.ts", duration=9.5, size=100) for i in range(3)
        ]
        with (
            patch.object(services, "resolve_source", return_value="src"),
            patch.object(services, "codec_args", return_value=([], "")),
            patch.object(services, "_ffmpeg_segments", return_value=fresh),
        ):
            self.assertFalse(services.resplit_keeping_progress(self.video))
        fresh_same = [
            Segment(video=self.video, index=i, filename=f"seg_{i:05d}.ts", duration=10, size=120) for i in range(3)
        ]
        with (
            patch.object(services, "resolve_source", return_value="src"),
            patch.object(services, "codec_args", return_value=([], "")),
            patch.object(services, "_ffmpeg_segments", return_value=fresh_same),
        ):
            self.assertTrue(services.resplit_keeping_progress(self.video))
        sizes = list(self.video.segments.order_by("index").values_list("size", flat=True))
        self.assertEqual(sizes, [100, 100, 120])  # faqat yuklanmagani yangilanadi


class SocialLoginTests(TestCase):
    def _session(self):
        data = self.client.post("/api/v2/session/").json()
        return data["access_token"], {"HTTP_AUTHORIZATION": f"Bearer {data['access_token']}"}

    def _login(self, headers, info, provider="google", **extra):
        with patch.object(social_auth, "verify", return_value=info):
            return self.client.post(
                "/api/v2/auth/social/",
                data=json.dumps({"provider": provider, "id_token": "a.b.c", **extra}),
                content_type="application/json",
                **headers,
            )

    def test_guest_is_linked_and_email_verified(self):
        _, h = self._session()
        info = {"sub": "g1", "email": "ali@example.com", "email_verified": True, "first_name": "Ali", "last_name": "V"}
        resp = self._login(h, info)
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertFalse(body["switched"])
        self.assertTrue(body["profile"]["email_verified"])
        self.assertEqual(body["profile"]["first_name"], "Ali")
        self.assertEqual(AppUser.objects.get(google_sub="g1").email, "ali@example.com")

    def test_second_device_switches_to_existing_account(self):
        first_token, h1 = self._session()
        info = {"sub": "a1", "email": "x@privaterelay.appleid.com", "email_verified": True, "first_name": "", "last_name": ""}
        self._login(h1, info, provider="apple", first_name="Vali")
        _, h2 = self._session()
        body = self._login(h2, info, provider="apple").json()
        self.assertTrue(body["switched"])
        owner = AppUser.objects.get(apple_sub="a1")
        self.assertEqual(body["user_id"], str(owner.pk))
        self.assertEqual(owner.first_name, "Vali")
        # Yangi token ham, birinchi qurilmaning tokeni ham ishlaydi.
        for token in (body["access_token"], first_token):
            resp = self.client.get("/api/v2/profile/", HTTP_AUTHORIZATION=f"Bearer {token}")
            self.assertEqual(resp.json()["profile"]["user_id"], str(owner.pk))

    def test_matches_verified_email_account(self):
        existing = AppUser.objects.create(email="ali@example.com", email_verified=True)
        _, h = self._session()
        info = {"sub": "g2", "email": "ALI@example.com", "email_verified": True, "first_name": "", "last_name": ""}
        body = self._login(h, info).json()
        self.assertTrue(body["switched"])
        self.assertEqual(body["user_id"], str(existing.pk))

    def test_invalid_token(self):
        _, h = self._session()
        with patch.object(social_auth, "verify", side_effect=social_auth.SocialAuthError("Token yaroqsiz")):
            resp = self.client.post(
                "/api/v2/auth/social/",
                data=json.dumps({"provider": "google", "id_token": "bad"}),
                content_type="application/json",
                **h,
            )
        self.assertEqual(resp.status_code, 400)

    def test_real_verification_rejects_unconfigured_and_garbage(self):
        with self.assertRaises(social_auth.SocialAuthError):
            social_auth.verify("google", "not-a-jwt")
        with override_settings(GOOGLE_CLIENT_IDS=[]), self.assertRaises(social_auth.SocialAuthError):
            social_auth.verify("google", "a.b.c")


class PublicPagesTests(TestCase):
    def test_pages_render_without_login(self):
        for url, text in (("/app/", "Tomosha"), ("/privacy/", "Maxfiylik siyosati"), ("/terms/", "Foydalanish shartlari")):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, url)
            self.assertContains(resp, text)
        self.assertContains(self.client.get("/privacy/"), "Limited Use")


class AvatarTests(TestCase):
    JPEG = b"\xff\xd8\xff\xe0" + b"0" * 100

    def setUp(self):
        data = self.client.post("/api/v2/session/").json()
        self.h = {"HTTP_AUTHORIZATION": f"Bearer {data['access_token']}"}
        self.user = AppUser.objects.get(pk=data["user_id"])

    def _upload(self, content, name="a.jpg"):
        from django.core.files.uploadedfile import SimpleUploadedFile

        return self.client.post(
            "/api/v2/profile/avatar/", {"avatar": SimpleUploadedFile(name, content)}, **self.h
        )

    def test_upload_replace_and_serve(self):
        with patch.object(r2, "enabled", return_value=True), patch.object(r2, "put_bytes") as put, patch.object(
            r2, "delete"
        ) as delete:
            resp = self._upload(self.JPEG)
            self.assertEqual(resp.status_code, 200)
            first = AppUser.objects.get(pk=self.user.pk).avatar_key
            self.assertTrue(first.startswith(f"avatars/{self.user.pk}/") and first.endswith(".jpg"))
            self.assertIn("/avatar/?v=", resp.json()["profile"]["avatar_url"])
            put.assert_called_once()
            self._upload(self.JPEG)
            delete.assert_called_once_with(first)
        with patch.object(r2, "enabled", return_value=True), patch.object(
            r2, "presign_get", return_value="https://r2.example/x"
        ):
            resp = self.client.get(f"/api/v2/users/{self.user.pk}/avatar/", **self.h)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp["Location"], "https://r2.example/x")

    def test_rejects_non_image(self):
        with patch.object(r2, "enabled", return_value=True), patch.object(r2, "put_bytes") as put:
            resp = self._upload(b"<svg></svg>", "a.svg")
        self.assertEqual(resp.status_code, 400)
        put.assert_not_called()

    def test_delete(self):
        AppUser.objects.filter(pk=self.user.pk).update(avatar_key="avatars/x/y.jpg")
        with patch.object(r2, "delete") as delete:
            resp = self.client.delete("/api/v2/profile/avatar/", **self.h)
        self.assertIsNone(resp.json()["profile"]["avatar_url"])
        delete.assert_called_once_with("avatars/x/y.jpg")


class FollowTests(TestCase):
    def _session(self):
        data = self.client.post("/api/v2/session/").json()
        return AppUser.objects.get(pk=data["user_id"]), {"HTTP_AUTHORIZATION": f"Bearer {data['access_token']}"}

    def setUp(self):
        self.me, self.h = self._session()
        self.a, _ = self._session()
        self.b, _ = self._session()
        self.a.first_name = "Ali"
        self.a.save()

    def _video(self, owner, title, **kw):
        kw.setdefault("status", "ready")
        kw.setdefault("moderation", "approved")
        return Video.objects.create(owner=owner, title=title, source_key=f"sources/{title}.mp4", **kw)

    def test_follow_unfollow_and_channel(self):
        url = f"/api/v2/users/{self.a.pk}/follow/"
        resp = self.client.post(url, **self.h)
        self.assertEqual(resp.json(), {"following": True, "follower_count": 1})
        self.client.post(url, **self.h)  # takroriy — xato emas
        ch = self.client.get(f"/api/v2/users/{self.a.pk}/", **self.h).json()["channel"]
        self.assertEqual((ch["name"], ch["following"], ch["follower_count"], ch["is_me"]), ("Ali", True, 1, False))
        resp = self.client.delete(url, **self.h)
        self.assertEqual(resp.json(), {"following": False, "follower_count": 0})

    def test_cannot_follow_self(self):
        resp = self.client.post(f"/api/v2/users/{self.me.pk}/follow/", **self.h)
        self.assertEqual(resp.status_code, 400)

    def test_following_list_and_feed(self):
        self._video(self.a, "a-old")
        self._video(self.b, "b-new")
        self._video(self.b, "b-pending", moderation="pending")
        Video.objects.filter(title="a-old").update(created_at=timezone.now() - timedelta(days=2))
        for u in (self.a, self.b):
            self.client.post(f"/api/v2/users/{u.pk}/follow/", **self.h)
        stranger, _ = self._session()
        self._video(stranger, "stranger")

        channels = self.client.get("/api/v2/following/", **self.h).json()["results"]
        self.assertEqual([c["user_id"] for c in channels], [str(self.b.pk), str(self.a.pk)])

        feed = self.client.get("/api/v2/feed/?kind=all&following=1", **self.h).json()
        self.assertEqual([v["title"] for v in feed["results"]], ["b-new", "a-old"])
        one = self.client.get(f"/api/v2/feed/?kind=all&owner={self.a.pk}", **self.h).json()
        self.assertEqual([v["title"] for v in one["results"]], ["a-old"])
        bad = self.client.get("/api/v2/feed/?kind=all&owner=nope", **self.h)
        self.assertEqual(bad.status_code, 400)


@override_settings(PROCESSING_MODE="workers", WORKER_LEASE_SECONDS=600, DELETE_SOURCE_AFTER_UPLOAD=True)
class WorkerQueueTests(TestCase):
    def setUp(self):
        from videos.models import Worker

        self.worker, token = Worker.create_with_token("ali")
        self.h = {"HTTP_AUTHORIZATION": f"Worker {token}"}
        self.other, other_token = Worker.create_with_token("vali")
        self.h_other = {"HTTP_AUTHORIZATION": f"Worker {other_token}"}
        self.video = Video.objects.create(title="Kino", source_key="sources/kino.mp4")
        self.account = Account.objects.create(username="nodeone", api_token="tok", quota_mb=100)

    def post(self, path, payload=None, headers=None):
        return self.client.post(
            f"/api/worker/{path}", json.dumps(payload or {}), content_type="application/json", **(headers or self.h)
        )

    def _claim(self, headers=None):
        with patch.object(r2, "presign_get", return_value="https://r2/src"):
            return self.post("claim/", headers=headers)

    def _result(self, n=2):
        return {
            "duration": 15.5,
            "portrait": False,
            "note": "",
            "thumbnail": True,
            "segments": [{"filename": f"seg_{i:05d}.ts", "duration": 10.0 if i < n - 1 else 5.5, "size": 1000} for i in range(n)],
        }

    def test_requires_valid_token(self):
        resp = self.post("claim/", headers={"HTTP_AUTHORIZATION": "Worker nope"})
        self.assertEqual(resp.status_code, 401)

    def test_process_enqueues_instead_of_running_ffmpeg(self):
        with patch("videos.services.threading.Thread") as thread:
            self.assertTrue(services.process_in_background(self.video.pk))
        thread.assert_not_called()
        self.video.refresh_from_db()
        self.assertEqual((self.video.status, self.video.worker_stage), ("processing", "queued"))
        self.assertTrue(services.is_running(self.video.pk))
        self.assertFalse(services.process_in_background(self.video.pk))  # ikki marta navbatga qo'yilmaydi

    def test_claim_gives_job_once_and_hides_secrets(self):
        services.enqueue(self.video.pk)
        job = self._claim().json()["job"]
        self.assertEqual(job["uid"], self.video.uid)
        self.assertEqual(job["source_url"], "https://r2/src")
        self.assertTrue(job["need_thumbnail"])
        self.assertNotIn("api_token", json.dumps(job))
        self.assertIsNone(self._claim(self.h_other).json()["job"])  # boshqa worker'ga berilmaydi

    def test_expired_lease_goes_to_another_worker(self):
        services.enqueue(self.video.pk)
        self._claim()
        Video.objects.filter(pk=self.video.pk).update(lease_until=timezone.now() - timedelta(seconds=1))
        job = self._claim(self.h_other).json()["job"]
        self.assertEqual(job["uid"], self.video.uid)
        # Eski worker endi bu ishga yozolmaydi.
        resp = self.post(f"jobs/{self.video.uid}/heartbeat/", {"progress": "x"})
        self.assertEqual(resp.status_code, 409)
        self.assertTrue(resp.json()["cancel"])

    def test_urls_only_for_valid_names(self):
        services.enqueue(self.video.pk)
        self._claim()
        with patch.object(r2, "presign_put", side_effect=lambda key: f"https://r2/put/{key}"):
            ok = self.post(f"jobs/{self.video.uid}/urls/", {"files": ["seg_00000.ts", "thumbnail.jpg"]})
            bad = self.post(f"jobs/{self.video.uid}/urls/", {"files": ["../../etc/passwd"]})
        urls = ok.json()["urls"]
        self.assertEqual(urls["seg_00000.ts"], f"https://r2/put/work/{self.video.uid}/seg_00000.ts")
        self.assertEqual(urls["thumbnail.jpg"], f"https://r2/put/thumbnails/{self.video.uid}.jpg")
        self.assertEqual(bad.status_code, 400)

    def test_done_then_distribute_to_nodes(self):
        services.enqueue(self.video.pk)
        self._claim()
        with patch("videos.services.distribute_in_background") as dist, self.captureOnCommitCallbacks(execute=True):
            resp = self.post(f"jobs/{self.video.uid}/done/", self._result())
        self.assertEqual(resp.status_code, 200)
        dist.assert_called_once_with(self.video.pk)
        self.video.refresh_from_db()
        self.assertEqual(self.video.worker_stage, "distributing")
        self.assertEqual(self.video.segments.count(), 2)
        self.assertEqual(self.video.thumbnail_key, f"thumbnails/{self.video.uid}.jpg")
        self.assertAlmostEqual(self.video.duration_seconds, 15.5)

        with patch.object(r2, "get_bytes", return_value=b"ts") as get, patch.object(pa, "upload_file") as up, patch.object(
            r2, "delete"
        ) as delete, patch.object(r2, "enabled", return_value=True), patch("videos.services._notify_admins"):
            services.distribute(self.video.pk)
        self.video.refresh_from_db()
        self.assertEqual((self.video.status, self.video.worker_stage), ("ready", ""))
        self.assertEqual(get.call_count, 2)
        self.assertEqual(up.call_count, 3)  # 2 segment + index.m3u8
        deleted = {c.args[0] for c in delete.call_args_list}
        self.assertIn(f"work/{self.video.uid}/seg_00000.ts", deleted)
        self.assertIn("sources/kino.mp4", deleted)
        self.assertIn("nodeone", self.video.playlist)

    def test_distribution_error_resumes_without_reencoding(self):
        services.enqueue(self.video.pk)
        self._claim()
        with patch("videos.services.distribute_in_background"):
            self.post(f"jobs/{self.video.uid}/done/", self._result())
        with patch.object(r2, "get_bytes", side_effect=r2.R2Error("tarmoq")), patch("videos.services._notify_admins"):
            services.distribute(self.video.pk)
        self.video.refresh_from_db()
        self.assertEqual((self.video.status, self.video.worker_stage), ("error", "distributing"))
        with patch("videos.services.distribute_in_background") as dist, self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(services.process_in_background(self.video.pk))
        self.video.refresh_from_db()
        # Navbatga qaytmaydi — tarqatish davom etadi.
        self.assertEqual(self.video.worker_stage, "distributing")
        dist.assert_called_once_with(self.video.pk)

    def test_fail_requeues_then_gives_up(self):
        services.enqueue(self.video.pk)
        for attempt in range(services.WORKER_MAX_ATTEMPTS):
            self._claim()
            with patch("videos.services._notify_admins"):
                self.post(f"jobs/{self.video.uid}/fail/", {"error": "ffmpeg yiqildi"})
            self.video.refresh_from_db()
        self.assertEqual(self.video.status, "error")
        self.assertIn("ffmpeg yiqildi", self.video.log)
        self.worker.refresh_from_db()
        self.assertEqual(self.worker.jobs_failed, services.WORKER_MAX_ATTEMPTS)

    def test_bad_result_rejected(self):
        services.enqueue(self.video.pk)
        self._claim()
        result = self._result()
        result["segments"][1]["filename"] = "seg_00007.ts"
        resp = self.post(f"jobs/{self.video.uid}/done/", result)
        self.assertEqual(resp.status_code, 400)

    @override_settings(PROCESSING_MODE="local")
    def test_disabled_in_local_mode(self):
        self.assertEqual(self.post("claim/").status_code, 503)

    def test_restart_resumes_distribution_and_requeues_legacy(self):
        legacy = Video.objects.create(title="eski", source_key="sources/eski.mp4", status="processing")
        Video.objects.filter(pk=self.video.pk).update(status="processing", worker_stage="distributing")
        with patch("videos.services.distribute_in_background", return_value=True) as dist:
            services.resume_orphaned()
        dist.assert_called_once_with(self.video.pk)
        legacy.refresh_from_db()
        self.assertEqual(legacy.worker_stage, "queued")


class CatalogTestBase(TestCase):
    def _session(self):
        data = self.client.post("/api/v2/session/").json()
        return AppUser.objects.get(pk=data["user_id"]), {"HTTP_AUTHORIZATION": f"Bearer {data['access_token']}"}

    def setUp(self):
        self.me, self.h = self._session()
        self.other, self.oh = self._session()

    def _video(self, owner, title, **kw):
        kw.setdefault("status", "ready")
        kw.setdefault("moderation", "approved")
        return Video.objects.create(owner=owner, title=title, source_key=f"sources/{title}.mp4", **kw)

    def _json(self, method, url, data=None, headers=None):
        return getattr(self.client, method)(
            url, data=json.dumps(data or {}), content_type="application/json", **(headers or self.h)
        )


class CategoryApiTests(CatalogTestBase):
    def test_seeded_and_admin_controls_visibility(self):
        names = [c["name"] for c in self.client.get("/api/v2/categories/", **self.h).json()["results"]]
        self.assertEqual(names[0], "Film")
        Category.objects.filter(kind="video", name="Avto").update(enabled=False)
        names = [c["name"] for c in self.client.get("/api/v2/categories/", **self.h).json()["results"]]
        self.assertNotIn("Avto", names)
        music = self.client.get("/api/v2/categories/?kind=music", **self.h).json()["results"]
        self.assertIn("Rap", [c["name"] for c in music])

    @override_settings(PROCESSING_ENABLED=True, REQUIRE_EMAIL_VERIFICATION=False)
    @patch("videos.r2.enabled", return_value=True)
    @patch("videos.r2.presign_put", return_value="https://r2/put")
    def test_upload_requires_known_category(self, *_):
        body = {"filename": "a.mp4", "size_bytes": 10, "title": "A"}
        bad = self._json("post", "/api/v2/videos/upload/", {**body, "category": "Yo'q"})
        self.assertEqual(bad.status_code, 400)
        ok = self._json("post", "/api/v2/videos/upload/", {**body, "category": "film"})
        self.assertEqual(ok.status_code, 201)
        self.assertEqual(ok.json()["video"]["category"], "Film")  # kanonik nom


    def test_app_admin_creates_edits_deletes(self):
        body = {"kind": "video", "name": "Baliq ovi", "name_ru": "Рыбалка", "icon": "🎣"}
        self.assertEqual(self._json("post", "/api/v2/categories/", body).status_code, 403)
        self.me.is_admin = True
        self.me.save(update_fields=["is_admin"])
        resp = self._json("post", "/api/v2/categories/", body)
        self.assertEqual(resp.status_code, 201)
        cat = resp.json()["category"]
        self.assertEqual(self._json("post", "/api/v2/categories/", body).status_code, 400)  # takror
        self.assertEqual(self._json("post", "/api/v2/categories/", {"name": " "}).status_code, 400)
        names = [c["name"] for c in self.client.get("/api/v2/categories/", **self.h).json()["results"]]
        self.assertEqual(names[-1], "Baliq ovi")  # oxiriga qo'shiladi

        url = f"/api/v2/categories/{cat['id']}/"
        edited = self._json("patch", url, {"name": "Sayr", "show_on_home": False}).json()["category"]
        self.assertEqual((edited["name"], edited["show_on_home"]), ("Sayr", False))
        self.assertEqual(self.client.delete(url, **self.oh).status_code, 403)
        self.assertEqual(self.client.delete(url, **self.h).json(), {"deleted": True})
        self.assertFalse(Category.objects.filter(pk=cat["id"]).exists())
        self.assertTrue(self.client.get("/api/v2/profile/", **self.h).json()["profile"]["is_admin"])


class DirectMediaTests(CatalogTestBase):
    @patch("videos.r2.enabled", return_value=True)
    @patch("videos.r2.presign_get", side_effect=lambda key, expires=0: f"https://r2/{key}")
    def test_feed_has_direct_thumbnail_and_gzip(self, *_):
        self.other.avatar_key = "avatars/o.jpg"
        self.other.save(update_fields=["avatar_key"])
        self._video(self.other, "bir", thumbnail_key="thumbs/bir.jpg")
        resp = self.client.get("/api/v2/feed/?kind=all", HTTP_ACCEPT_ENCODING="gzip", **self.h)
        self.assertEqual(resp["Content-Encoding"], "gzip")
        import gzip
        import json as _json

        item = _json.loads(gzip.decompress(resp.content))["results"][0]
        self.assertEqual(item["thumbnail_direct_url"], "https://r2/thumbs/bir.jpg")
        self.assertEqual(item["owner"]["avatar_direct_url"], "https://r2/avatars/o.jpg")
        self.assertIn("/thumbnail", item["thumbnail_url"])  # barqaror kalit saqlanadi


class PlaylistApiTests(CatalogTestBase):
    def test_create_add_list_and_home(self):
        v1 = self._video(self.me, "one", duration_seconds=60)
        v2 = self._video(self.other, "two", duration_seconds=30)
        resp = self._json("post", "/api/v2/playlists/", {"title": "Sevimlilar", "video_uid": v1.uid})
        self.assertEqual(resp.status_code, 201)
        pl = resp.json()["playlist"]
        self.assertEqual((pl["video_count"], pl["total_seconds"], pl["is_mine"]), (1, 60, True))

        url = f"/api/v2/playlists/{pl['uid']}/videos/"
        self.assertEqual(self._json("post", url, {"video_uid": v2.uid}).status_code, 201)
        self.assertEqual(self._json("post", url, {"video_uid": v2.uid}).json(), {"added": False})

        mine = self.client.get(f"/api/v2/playlists/?mine=1&contains={v2.uid}", **self.h).json()["results"]
        self.assertTrue(mine[0]["contains"])
        detail = self.client.get(f"/api/v2/playlists/{pl['uid']}/", **self.oh).json()
        self.assertEqual([v["title"] for v in detail["videos"]], ["one", "two"])

        self._json("put", url, {"video_uids": [v2.uid, v1.uid]})
        detail = self.client.get(f"/api/v2/playlists/{pl['uid']}/", **self.h).json()
        self.assertEqual([v["title"] for v in detail["videos"]], ["two", "one"])

        home = self.client.get("/api/v2/playlists/", **self.oh).json()["results"]
        self.assertEqual([p["title"] for p in home], ["Sevimlilar"])

    def test_private_hidden_and_only_owner_edits(self):
        pl = Playlist.objects.create(owner=self.me, title="Sir", visibility="private")
        self.assertEqual(self.client.get(f"/api/v2/playlists/{pl.uid}/", **self.oh).status_code, 404)
        pub = Playlist.objects.create(owner=self.me, title="Ochiq")
        self.assertEqual(self._json("patch", f"/api/v2/playlists/{pub.uid}/", {"title": "X"}, self.oh).status_code, 403)
        self.assertEqual(self.client.delete(f"/api/v2/playlists/{pub.uid}/", **self.h).status_code, 200)
        # Bo'sh playlist bosh ekranga chiqmaydi.
        Playlist.objects.create(owner=self.me, title="Bo'sh")
        self.assertEqual(self.client.get("/api/v2/playlists/", **self.oh).json()["results"], [])

    def test_hidden_videos_not_counted_for_others(self):
        pl = Playlist.objects.create(owner=self.me, title="Aralash")
        pl.items.create(video=self._video(self.me, "ok"), position=0)
        pl.items.create(video=self._video(self.me, "wait", moderation="pending"), position=1)
        mine = self.client.get(f"/api/v2/playlists/{pl.uid}/", **self.h).json()
        theirs = self.client.get(f"/api/v2/playlists/{pl.uid}/", **self.oh).json()
        self.assertEqual((mine["playlist"]["video_count"], len(mine["videos"])), (2, 2))
        self.assertEqual((theirs["playlist"]["video_count"], len(theirs["videos"])), (1, 1))


@override_settings(REQUIRE_EMAIL_VERIFICATION=False, MUSIC_MAX_UPLOAD_MB=10)
@patch("videos.r2.enabled", return_value=True)
@patch("videos.r2.presign_put", return_value="https://r2/put")
@patch("videos.r2.presign_get", return_value="https://r2/get")
class TrackApiTests(CatalogTestBase):
    def _upload(self, **extra):
        body = {"filename": "song.mp3", "size_bytes": 1000, "title": "Qo'shiq", "artist": "Ijrochi", "genre": "rap"}
        body.update(extra)
        return self._json("post", "/api/v2/tracks/upload/", body)

    def test_upload_complete_and_moderation(self, *_):
        resp = self._upload(cover={"filename": "c.jpg", "size_bytes": 100}, duration_seconds=181.5)
        self.assertEqual(resp.status_code, 201)
        data = resp.json()
        self.assertIn("cover_upload", data)
        uid = data["track"]["uid"]
        self.assertEqual(data["track"]["genre"], "Rap")

        with patch("videos.r2.object_size", return_value=None):
            self.assertEqual(self.client.post(f"/api/v2/tracks/{uid}/complete/", **self.h).status_code, 409)
        with patch("videos.r2.object_size", return_value=1000), patch(
            "videos.telegram_bot.send_track_moderation_request"
        ) as notify:
            done = self.client.post(f"/api/v2/tracks/{uid}/complete/", **self.h).json()["track"]
        self.assertEqual((done["status"], done["moderation"]), ("ready", "pending"))
        notify.assert_called_once()
        self.assertEqual(done["stream_url"], "https://r2/get")

        # Tasdiqlanmaguncha boshqalar ko'rmaydi.
        self.assertEqual(self.client.get("/api/v2/tracks/", **self.oh).json()["count"], 0)
        self.assertEqual(self.client.get("/api/v2/tracks/?mine=1", **self.h).json()["count"], 1)
        Track.objects.filter(uid=uid).update(moderation="approved")
        listing = self.client.get("/api/v2/tracks/?q=ijro", **self.oh).json()
        self.assertEqual(listing["count"], 1)

        self.assertEqual(self.client.post(f"/api/v2/tracks/{uid}/like/", **self.oh).json()["like_count"], 1)
        self.client.post(f"/api/v2/tracks/{uid}/play/", **self.oh)
        self.assertEqual(Track.objects.get(uid=uid).play_count, 1)

    def test_lyrics_plain_lrc_and_srt(self, *_):
        plain = self._upload(lyrics="Birinchi satr\nIkkinchi satr").json()["track"]
        self.assertEqual((plain["has_lyrics"], plain["lyrics_synced"]), (True, False))
        self.assertNotIn("lyrics", plain)  # ro'yxatlarda matn yuborilmaydi
        detail = self.client.get(f"/api/v2/tracks/{plain['uid']}/", **self.h).json()["track"]
        self.assertEqual(detail["lyrics"], "Birinchi satr\nIkkinchi satr")

        srt = "1\n00:00:01,500 --> 00:00:03,000\n<i>Salom</i>\n\n2\n00:01:02,250 --> 00:01:04,000\nDunyo\nkeng\n"
        uid = self._upload(lyrics=srt).json()["track"]["uid"]
        track = Track.objects.get(uid=uid)
        self.assertEqual(track.lyrics, "[00:01.50] Salom\n[01:02.25] Dunyo keng")
        patched = self._json("patch", f"/api/v2/tracks/{uid}/", {"lyrics": "[00:05.00] Yangi"}).json()["track"]
        self.assertTrue(patched["lyrics_synced"])
        self.assertEqual(patched["lyrics"], "[00:05.00] Yangi")
        self.assertEqual(self._upload(lyrics="x" * 20001).status_code, 400)

    def test_validation(self, *_):
        self.assertEqual(self._upload(filename="x.exe").status_code, 400)
        self.assertEqual(self._upload(size_bytes=11 * 1024 * 1024).status_code, 413)
        self.assertEqual(self._upload(artist="").status_code, 400)
        self.assertEqual(self._upload(genre="Yo'q janr").status_code, 400)

    def test_clip_must_be_own_video(self, *_):
        theirs = self._video(self.other, "klip")
        self.assertEqual(self._upload(clip_uid=theirs.uid).status_code, 400)
        mine = self._video(self.me, "mening klipim")
        resp = self._upload(clip_uid=mine.uid)
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.json()["track"]["clip"]["uid"], mine.uid)

    def test_owner_delete_removes_files(self, *_):
        uid = self._upload().json()["track"]["uid"]
        self.assertEqual(self.client.delete(f"/api/v2/tracks/{uid}/", **self.oh).status_code, 404)
        with patch("videos.r2.delete") as delete:
            self.assertEqual(self.client.delete(f"/api/v2/tracks/{uid}/", **self.h).status_code, 200)
        delete.assert_called()
        self.assertFalse(Track.objects.filter(uid=uid).exists())


class KinoImportTests(TestCase):
    """Admin botga kino yuboradi: caption → katalog → R2 (multipart) → Video."""

    CAPTION = "🎬 Kingsman 2 Oltin halqa yuqori sifatda\n📺 720p\n🔢 Kod: 549\n🌐 uzmovi.net"

    def _msg(self, mid=10, size=5 * 1024 * 1024, caption=CAPTION):
        return {
            "message_id": mid,
            "chat": {"id": 777, "type": "private"},
            "from": {"id": 777},
            "caption": caption,
            "video": {"file_id": f"F{mid}", "file_size": size, "duration": 5000, "width": 1280,
                      "height": 720, "mime_type": "video/mp4", "file_name": "kingsman.mp4"},
        }

    def test_catalog_loaded_from_kinolar_db(self):
        from videos.models import CatalogTitle

        self.assertGreater(CatalogTitle.objects.count(), 7900)
        self.assertEqual(CatalogTitle.objects.get(pk=16).alt_title, "PK")

    def test_parse_caption_film_and_serial(self):
        from videos.kino_import import parse_caption

        film = parse_caption(self.CAPTION)
        self.assertEqual(
            (film["title"], film["quality"], film["code"], film["episode"]),
            ("Kingsman 2 Oltin halqa", "720p", 549, None),
        )
        serial = parse_caption("🎬 Qashqirlar makoni 1 va 2 fasl\n166-qism\n📺 serial\n🔢 Kod: 441\n🌐 uzmovi.net")
        self.assertEqual((serial["title"], serial["episode"], serial["serial"], serial["code"]),
                         ("Qashqirlar makoni 1 va 2 fasl", 166, True, 441))
        self.assertEqual(parse_caption("Shunchaki nom")["title"], "Shunchaki nom")

    @patch("videos.r2.enabled", return_value=True)
    def test_create_import_uses_catalog_and_detects_duplicates(self, _):
        from videos.kino_import import create_import
        from videos.models import CatalogTitle

        cat = CatalogTitle.objects.get(pk=549)
        imp, created = create_import(self._msg())
        self.assertTrue(created)
        self.assertEqual((imp.catalog_id, imp.quality, imp.status), (549, "720p", "queued"))
        self.assertTrue(imp.title.startswith(cat.title))
        self.assertFalse(create_import(self._msg())[1])  # webhook takrori
        dup, _ = create_import(self._msg(mid=11))
        self.assertEqual(dup.status, "duplicate")

    @override_settings(TG_API_ID="", TG_API_HASH="")
    @patch("videos.r2.enabled", return_value=True)
    def test_big_file_without_api_keys_fails_clearly(self, _):
        from videos.kino_import import can_download, create_import

        imp, _ = create_import(self._msg(size=900 * 1024 * 1024))
        self.assertIn("TG_API_ID", can_download(imp))

    @patch("videos.r2.enabled", return_value=True)
    @patch("videos.kino_import.show_status")
    @patch("videos.services.process_in_background", return_value=True)
    def test_run_import_small_file_via_bot_api(self, process, *_):
        from videos import kino_import

        imp, _ = kino_import.create_import(self._msg())
        written = []

        class FakeWriter:
            def __init__(self, key, content_type=""):
                self.key = key

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def write(self, chunk):
                written.append(chunk)

        with patch("videos.r2.MultipartWriter", FakeWriter), patch(
            "videos.kino_import._download_bot_api", side_effect=lambda i, w, p: (w.write(b"x" * 100), 100)[1]
        ):
            kino_import.run_import(imp)
        imp.refresh_from_db()
        self.assertEqual(imp.status, "done")
        video = imp.video
        self.assertEqual((video.catalog_id, video.quality, video.moderation), (549, "720p", "approved"))
        self.assertTrue(video.source_key.startswith("sources/"))
        self.assertEqual(video.owner.first_name, "Tomosha Kino")
        self.assertIn("IMDb", video.description)
        process.assert_called_once_with(video.pk)

    def test_multipart_writer_splits_parts(self):
        from videos import r2

        calls = []
        with patch("videos.r2.create_multipart", return_value="UP"), patch(
            "videos.r2.upload_part", side_effect=lambda k, u, n, d: calls.append((n, len(d))) or f'"e{n}"'
        ), patch("videos.r2.complete_multipart") as complete:
            with r2.MultipartWriter("sources/x/a.mp4", part_size=10) as w:
                for _ in range(5):
                    w.write(b"1234567")  # 35 bayt
        self.assertEqual(calls, [(1, 10), (2, 10), (3, 10), (4, 5)])
        complete.assert_called_once_with("sources/x/a.mp4", "UP", ['"e1"', '"e2"', '"e3"', '"e4"'])

        with patch("videos.r2.create_multipart", return_value="UP"), patch(
            "videos.r2.upload_part", return_value='"e"'
        ), patch("videos.r2.abort_multipart") as abort, patch("videos.r2.complete_multipart") as complete2:
            with self.assertRaises(RuntimeError):
                with r2.MultipartWriter("k", part_size=10) as w:
                    w.write(b"x" * 25)
                    raise RuntimeError("uzildi")
        abort.assert_called_once()
        complete2.assert_not_called()


@override_settings(TG_API_ID="12345", TG_API_HASH="h" * 32, TELEGRAM_BOT_TOKEN="1:x")
class KinoMtprotoTests(TestCase):
    """Katta fayl: har ~100 MB alohida yordamchi jarayonda yuklanadi (Telethon xotirani qaytarmaydi).

    Haqiqiy videos.mtproto_fetch jarayoni ishga tushiriladi, faqat telethon soxta paket bilan almashtiriladi.
    """

    FAKE_TELETHON = """
import os
PAYLOAD = bytes(range(256)) * (2621440 // 256)   # 2.5 MB

class _Msg:
    media = "MEDIA"

class TelegramClient:
    def __init__(self, session, api_id, api_hash, **kw):
        self.session = session
    async def connect(self):
        pass
    async def is_user_authorized(self):
        return self.session.value == "S"
    async def get_messages(self, peer, ids=None):
        return _Msg() if ids == 5 else None
    async def iter_download(self, media, offset=0, limit=None, request_size=0):
        end = len(PAYLOAD) if limit is None else min(len(PAYLOAD), offset + limit * request_size)
        for i in range(offset, end, request_size):
            yield PAYLOAD[i:min(i + request_size, end)]
    async def disconnect(self):
        pass
"""
    FAKE_SESSIONS = """
class StringSession:
    def __init__(self, value=None):
        self.value = value
"""

    def setUp(self):
        import tempfile
        from pathlib import Path

        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "telethon").mkdir()
        (tmp / "telethon" / "__init__.py").write_text(self.FAKE_TELETHON)
        (tmp / "telethon" / "sessions.py").write_text(self.FAKE_SESSIONS)
        env = patch.dict(os.environ, {"PYTHONPATH": str(tmp)})
        env.start()
        self.addCleanup(env.stop)

    def test_downloads_in_segments_through_subprocess(self):
        from videos import kino_import

        payload = bytes(range(256)) * (2621440 // 256)
        written, seen = [], []
        writer = MagicMock(write=lambda c: written.append(bytes(c)))
        imp = MagicMock(message_id=5, file_size=len(payload))
        with patch.object(kino_import, "MTPROTO_SEGMENT", 1024 * 1024), patch.object(
            kino_import, "_mtproto_session", return_value="S"
        ):
            size = kino_import._download_mtproto(imp, writer, seen.append)
        self.assertEqual(size, len(payload))
        self.assertEqual(b"".join(written), payload)
        self.assertEqual(seen[-1], len(payload))
        self.assertEqual(seen, sorted(seen))  # progress umumiy hajm bo'yicha o'sib boradi

    def test_missing_message_and_bad_session(self):
        from videos import kino_import

        writer = MagicMock()
        with patch.object(kino_import, "_mtproto_session", return_value="S"):
            with self.assertRaisesRegex(kino_import.ImportError_, "Xabar topilmadi"):
                kino_import._download_mtproto(MagicMock(message_id=99, file_size=10), writer, lambda n: None)
        with patch.object(kino_import, "_mtproto_session", return_value="yomon"):
            with self.assertRaisesRegex(kino_import.ImportError_, "avtorizatsiya"):
                kino_import._download_mtproto(MagicMock(message_id=5, file_size=10), writer, lambda n: None)

    def test_cancel_kills_helper(self):
        from videos import kino_import

        def progress(done):
            raise kino_import.ImportError_("Admin bekor qildi.")

        with patch.object(kino_import, "_mtproto_session", return_value="S"):
            with self.assertRaisesRegex(kino_import.ImportError_, "bekor"):
                kino_import._download_mtproto(MagicMock(message_id=5, file_size=10), MagicMock(), progress)


class ScheduleMinutesTests(TestCase):
    """Avto server jadvali daqiqada: masalan, har 50 daqiqada."""

    def test_parse_interval(self):
        from videos.telegram_bot import parse_interval

        self.assertEqual(parse_interval("50"), 50)
        self.assertEqual(parse_interval("50 daqiqa"), 50)
        self.assertEqual(parse_interval("2 soat"), 120)
        self.assertEqual(parse_interval("1.5s"), 90)
        self.assertIsNone(parse_interval("5"))  # 10 daqiqadan kam
        self.assertIsNone(parse_interval("abc"))
        self.assertIsNone(parse_interval("31 kun"))

    def test_format_interval(self):
        from videos.models import format_interval

        self.assertEqual(format_interval(50), "50 daqiqa")
        self.assertEqual(format_interval(60), "1 soat")
        self.assertEqual(format_interval(90), "1 soat 30 daqiqa")

    @patch.object(pa_provisioner, "provision_accounts_in_background", return_value=MagicMock(pk=3))
    def test_tick_every_50_minutes(self, provision):
        from videos import scheduler

        config = AutoProvisionSettings.load()
        config.enabled = True
        config.interval_minutes = 50
        config.save()
        now = timezone.now()
        scheduler.tick(now)
        self.assertIn("har 50 daqiqada", provision.call_args.kwargs["reason"])
        scheduler.tick(now + timedelta(minutes=49))
        self.assertEqual(provision.call_count, 1)
        scheduler.tick(now + timedelta(minutes=50))
        self.assertEqual(provision.call_count, 2)


@override_settings(STT_DATASET_API_KEY="test-key", STT_DATASET_URL="https://stt.example/dataset")
class SttDatasetTests(TestCase):
    """STT dataset API: LRC → segments, yuborish, kuzatish, o'chirish va admin sahifasi."""

    LRC = "[ar:Ijrochi]\n[00:01.00] Birinchi satr\n[00:04.50]\n[00:06.00] Uzun satr\n[00:40.00] Oxirgi satr\n"

    def setUp(self):
        from videos.models import Track

        self.owner = AppUser.objects.create(first_name="Ali", email="ali@example.com", phone="+998901234567")
        self.track = Track.objects.create(
            owner=self.owner, title="Qo'shiq", artist="Sherali", audio_key="music/a.mp3",
            status="ready", duration_seconds=50, lyrics=self.LRC,
        )
        self.video = Video.objects.create(title="Ma'ruza", owner=self.owner, status="ready", playlist="#EXTM3U")

    @staticmethod
    def _resp(status=200, body=None):
        resp = MagicMock(status_code=status)
        resp.json.return_value = body if body is not None else {}
        return resp

    def test_lrc_segments_last_long_and_empty_lines(self):
        from videos.stt_dataset import lrc_segments

        segs = lrc_segments(self.LRC, duration=55)
        # Bo'sh satr (4.5) tashlanadi, lekin oldingi satrning oxirini belgilaydi.
        # 6.0–40.0 = 34 s (> 30) tashlanadi; oxirgisi trek oxirigacha (40–55).
        self.assertEqual(segs, [
            {"start": 1.0, "end": 4.5, "text": "Birinchi satr", "id": "line-2"},
            {"start": 40.0, "end": 55, "text": "Oxirgi satr", "id": "line-5"},
        ])
        self.assertEqual(lrc_segments("oddiy matn", 30), [])
        self.assertEqual(lrc_segments("[00:10.00] juda oxirida", 10.2), [])  # 0.2 s < 0.5

    def test_part_segments_shift(self):
        from videos.stt_dataset import _part_segments

        segs = [{"start": 1200.5, "end": 1205.0, "text": "a", "id": "line-1"},
                {"start": 1199.0, "end": 1201.0, "text": "chegarada", "id": "line-2"}]
        self.assertEqual(_part_segments(segs, 1200, 1200), [{"start": 0.5, "end": 5.0, "text": "a", "id": "line-1"}])

    def test_apply_item_counters(self):
        from videos.models import SttSubmission
        from videos.stt_dataset import apply_item

        sub = SttSubmission(external_id="track:x")
        apply_item(sub, {"id": "x1", "status": "pending", "updated_at": 100, "segments": [
            {"status": "approved", "sec": 6.4, "match": 0.9},
            {"status": "approved", "sec": 3.6, "match": 0.7},
            {"status": "rejected", "sec": 2, "match": None},
            {"status": "pending", "sec": 4},
        ]})
        self.assertEqual((sub.approved_count, sub.rejected_count, sub.pending_count), (2, 1, 1))
        self.assertEqual((sub.approved_seconds, sub.match_avg, sub.remote_id), (10.0, 0.8, "x1"))

    @skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg kerak")
    @patch("videos.stt_dataset._store_audio", return_value="")
    @patch("videos.stt_dataset.requests.request")
    def test_submit_track_with_lrc_and_duplicate(self, request, _store):
        import subprocess
        import tempfile

        from videos import stt_dataset
        from videos.models import SttSubmission

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        src = f"{tmp}/in.wav"
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=f=440:d=50", src], check=True)
        request.return_value = self._resp(202, {"id": "x9", "status": "queued", "updated_at": 5, "segments": []})

        with patch("videos.stt_dataset.audio_source", return_value=src):
            self.assertEqual(stt_dataset.queue_submissions([self.track]), 1)
            self.assertEqual(stt_dataset.queue_submissions([self.track]), 0)  # allaqachon faol
            stt_dataset.run_pending()

        sub = SttSubmission.objects.get(external_id=f"track:{self.track.uid}")
        self.assertEqual((sub.status, sub.remote_id, sub.kind, sub.sent_text_segments), ("queued", "x9", "song", 2))
        kwargs = request.call_args.kwargs
        self.assertEqual(request.call_args.args[:2], ("POST", "https://stt.example/dataset/v1/items"))
        self.assertEqual(kwargs["headers"], {"Authorization": "Bearer test-key"})
        data = kwargs["data"]
        self.assertEqual((data["source"], data["speaker"], data["speaker_name"]), ("hls-videos", "artist:sherali", "Sherali"))
        self.assertEqual([s["id"] for s in json.loads(data["segments"])], ["line-2", "line-5"])
        sent = json.dumps(data)
        self.assertNotIn("ali@example.com", sent)
        self.assertNotIn("+998", sent)

    @patch("videos.stt_dataset.requests.request")
    def test_refresh_updates_counters(self, request):
        from videos import stt_dataset
        from videos.models import SttSubmission

        sub = SttSubmission.objects.create(external_id="video:abc", remote_id="x1", status="queued", remote_updated_at=10)
        request.return_value = self._resp(200, {"items": [
            {"id": "x1", "external_id": "video:abc", "status": "reviewed", "updated_at": 20,
             "segments": [{"status": "approved", "sec": 5}, {"status": "rejected", "sec": 3}]},
            {"id": "zz", "external_id": "video:boshqa", "status": "pending", "updated_at": 21, "segments": []},
        ]})
        self.assertEqual(stt_dataset.refresh(), 1)
        self.assertEqual(request.call_args.kwargs["params"]["updated_after"], 9)
        sub.refresh_from_db()
        self.assertEqual((sub.status, sub.approved_count, sub.rejected_count, sub.remote_updated_at), ("reviewed", 1, 1, 20))

    @patch("videos.stt_dataset.time.sleep")
    @patch("videos.stt_dataset.requests.request")
    def test_retries_and_401(self, request, _sleep):
        import requests as rq

        from videos import stt_dataset

        request.side_effect = [rq.ConnectionError("x"), self._resp(503), self._resp(200, [])]
        self.assertEqual(stt_dataset.refresh(), 0)
        self.assertEqual(request.call_count, 3)
        request.side_effect = None
        request.return_value = self._resp(401, {"error": "unauthorized"})
        with self.assertRaises(stt_dataset.SttError) as ctx:
            stt_dataset.refresh()
        self.assertIn("STT_DATASET_API_KEY", str(ctx.exception))

    @patch("videos.stt_dataset.requests.request")
    def test_deleting_source_deletes_remote(self, request):
        from videos import stt_dataset
        from videos.models import SttSubmission

        SttSubmission.objects.create(external_id=f"video:{self.video.uid}", video=self.video, remote_id="x7", status="pending")
        request.return_value = self._resp(204)
        with self.captureOnCommitCallbacks(execute=True):
            self.video.delete()
        stt_dataset.purge_orphans()
        request.assert_called_once()
        self.assertEqual(request.call_args.args[:2], ("DELETE", "https://stt.example/dataset/v1/items/x7"))
        self.assertFalse(SttSubmission.objects.exists())

    @override_settings(STT_DATASET_API_KEY="")
    def test_without_key(self):
        from django.contrib.auth import get_user_model

        from videos import stt_dataset

        with self.assertRaises(stt_dataset.SttError):
            stt_dataset.queue_submissions([self.track])
        admin_user = get_user_model().objects.create_superuser("boss", "b@example.com", "x")
        self.client.force_login(admin_user)
        page = self.client.get("/admin/stt-dataset/")
        self.assertContains(page, "STT_DATASET_API_KEY sozlanmagan")
        resp = self.client.post("/admin/stt-dataset/send/", json.dumps({"items": [f"track:{self.track.uid}"]}),
                                content_type="application/json")
        self.assertEqual(resp.status_code, 400)

    def test_page_staff_only_and_lists(self):
        from django.contrib.auth import get_user_model

        User = get_user_model()
        self.assertEqual(self.client.get("/admin/stt-dataset/").status_code, 302)  # login'ga
        self.client.force_login(User.objects.create_user("oddiy", password="x"))
        self.assertEqual(self.client.get("/admin/stt-dataset/").status_code, 302)
        self.client.force_login(User.objects.create_user("staff", password="x", is_staff=True))
        page = self.client.get("/admin/stt-dataset/")
        self.assertEqual(page.status_code, 200)
        html = page.content.decode()
        self.assertLess(html.index("Ma&#x27;ruza"), html.index("Qo&#x27;shiq"))  # videolar birinchi
        self.assertContains(page, "LRC")
        empty = self.client.get("/admin/stt-dataset/?tab=results")
        self.assertContains(empty, "Hali hech narsa yuborilmagan")
        self.assertEqual(self.client.get("/admin/videos/sttsubmission/").url, "/admin/stt-dataset/")

    def _app_client(self, is_admin):
        user = AppUser.objects.create(is_admin=is_admin)
        token = f"tok-{user.pk}"
        AppUser.objects.filter(pk=user.pk).update(auth_token_hash=AppUser.hash_token(token))
        return {"HTTP_AUTHORIZATION": f"Bearer {token}"}

    @override_settings(STT_APP_ALL_USERS=False)
    def test_mobile_api_admin_only(self):
        self.assertEqual(self.client.get("/api/v2/stt/").status_code, 401)
        plain = self._app_client(False)
        for url in ("/api/v2/stt/", "/api/v2/stt/sources/", "/api/v2/stt/results/"):
            self.assertEqual(self.client.get(url, **plain).status_code, 403)
        self.assertEqual(self.client.post("/api/v2/stt/send/", "{}", content_type="application/json",
                                          **plain).status_code, 403)
        self.assertFalse(self.client.get("/api/v2/profile/", **plain).json()["profile"]["stt_access"])
        with self.settings(STT_APP_ALL_USERS=True):
            self.assertEqual(self.client.get("/api/v2/stt/", **plain).status_code, 200)
            self.assertTrue(self.client.get("/api/v2/profile/", **plain).json()["profile"]["stt_access"])

    @patch("videos.stt_dataset._request")
    def test_mobile_api_flow(self, request):
        from videos.models import SttSubmission

        auth = self._app_client(True)
        overview = self.client.get("/api/v2/stt/", **auth).json()
        self.assertTrue(overview["configured"])
        self.assertIn("approved", overview["stats"])
        self.assertNotIn("api_key", json.dumps(overview).lower())
        sources = self.client.get("/api/v2/stt/sources/", **auth).json()
        self.assertEqual([r["kind"] for r in sources["results"]], ["video", "track"])
        self.assertEqual(sources["results"][1]["text_label"], "LRC")
        only_tracks = self.client.get("/api/v2/stt/sources/?kind=track", **auth).json()
        self.assertEqual(len(only_tracks["results"]), 1)

        resp = self.client.post("/api/v2/stt/send/", json.dumps({"items": [f"track:{self.track.uid}"]}),
                                content_type="application/json", **auth)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["queued"], 1)
        sub = SttSubmission.objects.get()
        self.assertIsNone(sub.submitted_by)
        sub.status, sub.remote_id = "pending", "r1"
        sub.segments = [{"id": 1, "status": "approved", "start": 0, "end": 2, "submitted_text": "a",
                         "stt_text": "a", "text": "a", "match": 1.0}]
        sub.approved_count = 1
        sub.save()
        results = self.client.get("/api/v2/stt/results/", **auth).json()
        self.assertEqual(results["results"][0]["approved"], 1)
        detail = self.client.get(f"/api/v2/stt/results/{sub.pk}/", **auth).json()
        self.assertEqual(detail["segments"][0]["text"], "a")
        self.assertEqual(self.client.get("/api/v2/stt/results/999/", **auth).status_code, 404)
        request.return_value = self._resp(204)
        deleted = self.client.delete(f"/api/v2/stt/results/{sub.pk}/", **auth)
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(deleted.json()["result"]["status"]["code"], "deleted")


@override_settings(STT_DATASET_API_KEY="test-key", STT_DATASET_URL="https://stt.example/dataset")
class SttCrowdApiTests(TestCase):
    def setUp(self):
        self.user = AppUser.objects.create(first_name="Ali", email="ali@example.com", phone="+998901234567")
        self.token = f"tok-{self.user.pk}"
        AppUser.objects.filter(pk=self.user.pk).update(auth_token_hash=AppUser.hash_token(self.token))
        self.auth = {"HTTP_AUTHORIZATION": f"Bearer {self.token}"}
        self.remote = f"tomosha:{self.user.pk}"
        p = patch("videos.stt_dataset.requests.request")
        self.req = p.start()
        self.addCleanup(p.stop)
        s = patch("videos.stt_dataset.time.sleep")
        s.start()
        self.addCleanup(s.stop)

    @staticmethod
    def _resp(status=200, body=None):
        r = MagicMock(status_code=status)
        r.json.return_value = body if body is not None else {}
        return r

    def _consent(self):
        from videos.models import SttConsent

        SttConsent.objects.create(user=self.user, agreed_at=timezone.now())

    def test_review_sets_user_and_trusted_on_backend(self):
        self.req.return_value = self._resp(200, {"item": {"id": "o00001", "audio_url_m4a": "https://x/a.m4a"}, "left": 3})
        nxt = self.client.get("/api/v2/stt/review/next/", **self.auth)
        self.assertEqual(nxt.json()["item"]["id"], "o00001")
        self.assertEqual(self.req.call_args.kwargs["params"], {"user": self.remote})
        self.assertEqual(self.req.call_args.kwargs["headers"]["Authorization"], "Bearer test-key")

        self.req.return_value = self._resp(200, {"result": "voted", "stats": {"reviewed": 1}})
        body = {"action": "fix", "text": "salom", "user": "tomosha:hacker", "trusted": True}
        resp = self.client.post("/api/v2/stt/review/o00001/", json.dumps(body), content_type="application/json", **self.auth)
        self.assertEqual(resp.json()["result"], "voted")
        sent = self.req.call_args.kwargs["json"]
        self.assertEqual(sent, {"user": self.remote, "action": "fix", "text": "salom"})  # trusted yo'q, user — backenddan
        self.assertTrue(self.req.call_args.args[1].endswith("/v1/review/o00001"))

        AppUser.objects.filter(pk=self.user.pk).update(is_admin=True)
        self.client.post("/api/v2/stt/review/o00002/", json.dumps({"action": "correct"}),
                         content_type="application/json", **self.auth)
        self.assertIs(self.req.call_args.kwargs["json"]["trusted"], True)
        from videos.models import SttCrowdAction

        self.assertEqual(SttCrowdAction.objects.filter(kind="review").count(), 2)

    def test_errors_passed_through_and_server_down(self):
        self.req.return_value = self._resp(409, {"error": "already_voted", "message": "bu bo'lakka allaqachon javob bergansiz"})
        resp = self.client.post("/api/v2/stt/review/o1/", json.dumps({"action": "correct"}),
                                content_type="application/json", **self.auth)
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json()["message"], "bu bo'lakka allaqachon javob bergansiz")
        self.req.return_value = self._resp(503)
        down = self.client.get("/api/v2/stt/review/next/", **self.auth)
        self.assertEqual(down.status_code, 502)
        self.assertIn("vaqtincha", down.json()["message"])
        bad = self.client.post("/api/v2/stt/review/o1/", json.dumps({"action": "fix"}),
                               content_type="application/json", **self.auth)
        self.assertEqual(bad.status_code, 400)

    def test_read_requires_consent_and_uploads(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        self.assertEqual(self.client.get("/api/v2/stt/read/next/", **self.auth).json()["error"], "consent_required")
        self.req.return_value = self._resp(200, {})
        agree = self.client.post("/api/v2/stt/consent/", json.dumps({"agree": True}),
                                 content_type="application/json", **self.auth)
        self.assertTrue(agree.json()["agreed"])
        self.req.return_value = self._resp(200, {"prompt": {"id": "p00001", "text": "Salom"}, "left": 9})
        self.assertEqual(self.client.get("/api/v2/stt/read/next/?tag=1som", **self.auth).json()["prompt"]["id"], "p00001")
        self.assertEqual(self.req.call_args.kwargs["params"], {"user": self.remote, "tag": "1som"})

        self.req.return_value = self._resp(201, {"id": "o00009", "sec": 2.5, "stats": {}})
        audio = SimpleUploadedFile("rec.m4a", b"fake-audio", content_type="audio/mp4")
        up = self.client.post("/api/v2/stt/read/p00001/", {"audio": audio}, **self.auth)
        self.assertEqual(up.status_code, 201, up.content)
        kw = self.req.call_args.kwargs
        self.assertEqual(kw["data"]["user"], self.remote)
        self.assertEqual(kw["data"]["user_name"], "Ali")
        self.assertNotIn("ali@example.com", json.dumps(kw["data"]))
        self.assertEqual((kw["files"]["audio"][0], kw["files"]["audio"][2]), ("rec.m4a", "audio/mp4"))
        big = SimpleUploadedFile("big.m4a", b"x" * (5 * 1024 * 1024 + 1), content_type="audio/mp4")
        self.assertEqual(self.client.post("/api/v2/stt/read/p00001/", {"audio": big}, **self.auth).status_code, 413)

    def test_rate_limit_and_block(self):
        from videos.models import SttCrowdAction

        SttCrowdAction.objects.bulk_create(SttCrowdAction(user=self.user, kind="review") for _ in range(30))
        resp = self.client.post("/api/v2/stt/review/o1/", json.dumps({"action": "correct"}),
                                content_type="application/json", **self.auth)
        self.assertEqual(resp.status_code, 429)
        self.req.assert_not_called()
        AppUser.objects.filter(pk=self.user.pk).update(stt_blocked=True)
        self.assertEqual(self.client.get("/api/v2/stt/review/next/", **self.auth).status_code, 403)

    def test_revoke_consent_and_account_delete_remove_remote_data(self):
        self._consent()
        self.req.return_value = self._resp(200, {"deleted_recordings": 4})
        resp = self.client.post("/api/v2/stt/consent/", json.dumps({"agree": False}),
                                content_type="application/json", **self.auth)
        self.assertEqual(resp.json()["deleted_recordings"], 4)
        self.assertEqual(self.req.call_args.args[:2], ("DELETE", f"https://stt.example/dataset/v1/users/{self.remote}"))
        self.req.reset_mock()
        pk = self.user.pk
        with patch("videos.stt_crowd_api.threading.Thread") as thread:
            with self.captureOnCommitCallbacks(execute=True):
                self.user.delete()
        thread.assert_called_once()
        self.assertEqual(thread.call_args.kwargs["args"], (pk,))

    def test_prompts_and_me(self):
        self.req.return_value = self._resp(200, {"added": 2, "total": 1002})
        resp = self.client.post("/api/v2/stt/prompts/", json.dumps({"texts": "Birinchi gap.\n\n  Ikkinchi   gap. "}),
                                content_type="application/json", **self.auth)
        self.assertEqual(resp.json()["added"], 2)
        self.assertEqual(self.req.call_args.kwargs["json"], {"texts": ["Birinchi gap.", "Ikkinchi gap."], "tag": "umumiy"})
        with self.settings(STT_APP_ALL_USERS=False):
            denied = self.client.post("/api/v2/stt/prompts/", json.dumps({"texts": ["a b"]}),
                                      content_type="application/json", **self.auth)
            self.assertEqual(denied.status_code, 403)
        self.req.return_value = self._resp(200, {"review_queue": 5, "user": {"reviewed": 3}})
        me = self.client.get("/api/v2/stt/me/", **self.auth).json()
        self.assertEqual(me["user"]["reviewed"], 3)
        self.assertFalse(me["consent"]["agreed"])
