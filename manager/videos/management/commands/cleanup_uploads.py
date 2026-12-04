from datetime import timedelta

from django.core.management.base import BaseCommand

from videos import services


class Command(BaseCommand):
    help = "Tugallanmagan (tashlab ketilgan) mobil yuklashlarni R2 va bazadan o'chiradi."

    def add_arguments(self, parser):
        parser.add_argument("--hours", type=float, default=2, help="Shundan eski yuklashlar (soat)")

    def handle(self, *args, **options):
        removed, failed = services.cleanup_abandoned_uploads(timedelta(hours=options["hours"]))
        self.stdout.write(f"O'chirildi: {removed} ta, xato: {failed} ta.")
