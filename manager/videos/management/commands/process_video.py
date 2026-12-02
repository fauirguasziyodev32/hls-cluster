from django.core.management.base import BaseCommand, CommandError

from videos.models import Video
from videos.services import process_video


class Command(BaseCommand):
    help = "Videoni bo'lib, akkauntlarga yuklaydi. Yangi video: --path va --title; mavjudi: --id."

    def add_arguments(self, parser):
        parser.add_argument("--id", type=int)
        parser.add_argument("--path")
        parser.add_argument("--title")
        parser.add_argument("--transcode", action="store_true")

    def handle(self, *args, **opts):
        if opts["id"]:
            video = Video.objects.get(pk=opts["id"])
        elif opts["path"]:
            video = Video.objects.create(
                title=opts["title"] or opts["path"].rsplit("/", 1)[-1],
                source_path=opts["path"],
                transcode=opts["transcode"],
            )
        else:
            raise CommandError("--id yoki --path bering")

        video = process_video(video.pk)
        if video.status != "ready":
            raise CommandError(video.log)
        self.stdout.write(self.style.SUCCESS(f"Tayyor: /watch/{video.uid}/  ({video.progress()} segment)"))
