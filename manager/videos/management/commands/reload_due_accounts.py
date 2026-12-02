from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from videos import pa
from videos.models import Account


class Command(BaseCommand):
    help = "Reload muddati kelgan barcha faol PythonAnywhere akkauntlarini qayta yuklaydi."

    def add_arguments(self, parser):
        parser.add_argument("--force", action="store_true", help="Vaqtdan qat'i nazar hammasini reload qilish")

    def handle(self, *args, **options):
        now = timezone.now()
        force = options["force"]
        for account in Account.objects.filter(enabled=True):
            due = (
                force
                or account.last_reload_at is None
                or account.last_reload_at <= now - timedelta(days=account.reload_interval_days)
            )
            if not due:
                continue
            try:
                pa.reload_node(account)
                account.last_status = "CLI reload OK"
                account.save(update_fields=["last_status"])
                self.stdout.write(self.style.SUCCESS(f"OK: {account.username}"))
            except Exception as exc:
                account.last_status = f"CLI reload xato: {exc}"[:255]
                account.save(update_fields=["last_status"])
                self.stderr.write(self.style.ERROR(f"XATO ({account.username}): {exc}"))
