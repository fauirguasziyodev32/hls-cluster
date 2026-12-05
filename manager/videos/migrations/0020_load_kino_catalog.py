"""kinolar.db katalogini (7 975 film/serial) bazaga yuklaydi.

Manba: videos/data/kinolar.json.gz — har satr:
[id, type, title, alt_title, year, poster, imdb, description, duration, language, watch_url, genres, countries]
`id` — Telegram captiondagi "Kod".
"""
import gzip
import json
from pathlib import Path

from django.db import migrations

DATA = Path(__file__).resolve().parent.parent / "data" / "kinolar.json.gz"


def _clip(value, limit):
    return (value or "")[:limit]


def load(apps, schema_editor):
    CatalogTitle = apps.get_model("videos", "CatalogTitle")
    rows = json.loads(gzip.decompress(DATA.read_bytes()))
    existing = set(CatalogTitle.objects.values_list("id", flat=True))
    batch = []
    for tid, kind, title, alt, year, poster, imdb, desc, duration, lang, url, genres, countries in rows:
        if tid in existing:
            continue
        batch.append(
            CatalogTitle(
                id=tid,
                kind="serial" if kind == "serial" else "film",
                title=_clip(title, 200) or f"Kod {tid}",
                alt_title=_clip(alt, 200),
                year=year if isinstance(year, int) and 1800 < year < 2200 else None,
                imdb=imdb if isinstance(imdb, (int, float)) else None,
                poster_url=_clip(poster, 300) if (poster or "").startswith("http") else "",
                description=desc or "",
                duration_text=_clip(duration, 40),
                language=_clip(lang, 80),
                genres=genres or [],
                countries=countries or [],
                source_url=_clip(url, 300) if (url or "").startswith("http") else "",
            )
        )
    CatalogTitle.objects.bulk_create(batch, batch_size=500)


def unload(apps, schema_editor):
    apps.get_model("videos", "CatalogTitle").objects.all().delete()


class Migration(migrations.Migration):
    dependencies = [("videos", "0019_kino_catalog_telegram_import")]
    operations = [migrations.RunPython(load, unload)]
