from urllib.parse import urlparse

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from videos.telegram_bot import TelegramBotError, set_webhook


class Command(BaseCommand):
    help = "Telegram bot uchun HTTPS webhook'ni o'rnatadi."

    def handle(self, *args, **options):
        webhook_url = settings.TELEGRAM_WEBHOOK_URL or (
            f"{settings.MANAGER_PUBLIC_URL}/telegram/webhook/"
            if settings.MANAGER_PUBLIC_URL
            else ""
        )
        parsed = urlparse(webhook_url)
        if parsed.scheme != "https" or not parsed.netloc:
            raise CommandError(
                "TELEGRAM_WEBHOOK_URL yoki HTTPS MANAGER_PUBLIC_URL ni sozlang."
            )
        if not settings.TELEGRAM_BOT_TOKEN or not settings.TELEGRAM_WEBHOOK_SECRET:
            raise CommandError("Telegram bot tokeni va webhook secret sozlanmagan.")

        try:
            set_webhook(webhook_url)
        except TelegramBotError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(self.style.SUCCESS(f"Webhook o'rnatildi: {webhook_url}"))
