from datetime import timedelta
from unittest.mock import MagicMock, patch
from uuid import UUID

from django.test import TestCase, override_settings
from django.utils import timezone

from videos import cronjob_service, pa, pa_provisioner, services, temp_mail
from videos.models import Account, AutoReloadJob, CronJobAccount, ProvisionJob, Segment, Video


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
    @patch("videos.views.telegram_bot.handle_message")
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
        self.assertIn("Salom", mock_send.call_args.args[1])

        mock_send.reset_mock()
        unauthorized = {"from": {"id": 999}, "chat": {"id": 999, "type": "private"}, "text": "/start"}
        handle_message(request, unauthorized)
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
        text = videos_text(MagicMock())
        self.assertIn("Test upload", text)
        self.assertIn(f"https://manager.example/watch/{video.uid}/", text)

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
        self.assertEqual(resp.status_code, 302, getattr(resp, "content", b"")[:300])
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
