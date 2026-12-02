from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.test import TestCase, override_settings
from django.utils import timezone

from videos import cronjob_service, pa, pa_provisioner, services, temp_mail
from videos.models import Account, AutoReloadJob, CronJobAccount, ProvisionJob, Segment, Video


class UsernameBuilderTests(TestCase):
    def test_build_pa_username_sanitizes_and_prefixes(self):
        username = pa_provisioner.build_pa_username("Mening Yangi Video! #1 (2026)")
        self.assertTrue(username.startswith("ziyodev"))
        self.assertTrue(username.isalnum())
        self.assertLessEqual(len(username), 28)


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

        def fake_provision(**kwargs):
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
        self.assertEqual(video.segments.filter(account__isnull=True).count(), 0)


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
