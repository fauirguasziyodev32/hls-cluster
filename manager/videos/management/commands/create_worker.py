from django.core.management.base import BaseCommand, CommandError

from videos.models import Worker


class Command(BaseCommand):
    help = "Tashqi ffmpeg worker yaratadi va uning tokenini bir marta chiqaradi."

    def add_arguments(self, parser):
        parser.add_argument("name", help="Masalan: ali-render")

    def handle(self, *args, name, **options):
        if Worker.objects.filter(name=name).exists():
            raise CommandError(f"«{name}» nomli worker allaqachon bor")
        worker, token = Worker.create_with_token(name)
        self.stdout.write(f"Worker: {worker.name}\nWORKER_TOKEN={token}")
