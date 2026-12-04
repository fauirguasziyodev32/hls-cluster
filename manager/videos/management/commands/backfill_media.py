from django.core.management.base import BaseCommand
from django.db.models import Q

from videos import pa, r2
from videos.models import Video
from videos.services import ProcessError, backfill_media, needs_backfill


class Command(BaseCommand):
    help = (
        "Eski tayyor videolar uchun yo'q davomiylik, Shorts belgisi va muqovani "
        "node'dagi segmentlardan tiklaydi (asl fayl kerak emas, ffmpeg/ffprobe kerak)."
    )

    def add_arguments(self, parser):
        parser.add_argument("--id", type=int, action="append", dest="ids", help="Faqat shu video(lar); bir necha marta berish mumkin")
        parser.add_argument("--dry-run", action="store_true", help="Faqat qaysi videolar to'ldirilishini ko'rsatadi")
        parser.add_argument("--no-thumbnail", action="store_true", help="Muqova yaratmaydi, faqat davomiylik")

    def handle(self, *args, **opts):
        videos = Video.objects.filter(status="ready").filter(
            Q(duration_seconds__isnull=True)
            | Q(duration_seconds=0)
            | (Q(thumbnail="") | Q(thumbnail__isnull=True)) & Q(thumbnail_key="")
        )
        if opts["ids"]:
            videos = videos.filter(pk__in=opts["ids"])
        videos = [v for v in videos.order_by("pk") if needs_backfill(v)]

        if not videos:
            self.stdout.write("To'ldiriladigan video yo'q.")
            return

        done = failed = 0
        for video in videos:
            label = f"#{video.pk} {video.uid} «{video.title}»"
            if opts["dry_run"]:
                missing = []
                if not video.duration_seconds:
                    missing.append("davomiylik")
                if not (video.thumbnail or video.thumbnail_key):
                    missing.append("muqova")
                self.stdout.write(f"{label}: {', '.join(missing)} yo'q")
                continue
            try:
                changed = backfill_media(video, thumbnail=not opts["no_thumbnail"])
            except (ProcessError, pa.PAError, r2.R2Error) as exc:
                failed += 1
                self.stderr.write(self.style.ERROR(f"{label}: {exc}"))
                continue
            done += 1
            video.refresh_from_db()
            self.stdout.write(self.style.SUCCESS(
                f"{label}: {', '.join(changed) or 'o`zgarish yo`q'} "
                f"(davomiylik {video.duration_seconds:.1f} s, shorts={video.is_short})"
            ))

        if not opts["dry_run"]:
            self.stdout.write(f"Tayyor: {done} ta to'ldirildi, {failed} ta xato.")
