from django.db import migrations

VIDEO = [
    ("Film", "Фильмы", "Movies", "🎬"),
    ("Multfilm", "Мультфильмы", "Cartoons", "🧸"),
    ("Avto", "Авто", "Autos", "🚗"),
    ("Sayohat", "Путешествия", "Travel", "✈️"),
    ("Ko'ngilochar", "Развлечения", "Entertainment", "🎉"),
    ("Texnologiya", "Технологии", "Technology", "💻"),
    ("Ta'lim", "Образование", "Education", "📚"),
    ("Musiqa", "Музыка", "Music", "🎵"),
    ("Sport", "Спорт", "Sports", "⚽️"),
    ("Boshqa", "Другое", "Other", "✨"),
]
MUSIC = [
    ("Pop", "Поп", "Pop", "🎤"),
    ("O'zbek estrada", "Узбекская эстрада", "Uzbek pop", "🇺🇿"),
    ("Milliy", "Народная", "Folk", "🪕"),
    ("Rap", "Рэп", "Rap", "🎧"),
    ("Rok", "Рок", "Rock", "🎸"),
    ("Elektron", "Электронная", "Electronic", "🎛"),
    ("Klassik", "Классика", "Classical", "🎻"),
    ("Boshqa", "Другое", "Other", "✨"),
]


def seed(apps, schema_editor):
    Category = apps.get_model("videos", "Category")
    for kind, rows in (("video", VIDEO), ("music", MUSIC)):
        for order, (name, ru, en, icon) in enumerate(rows):
            Category.objects.get_or_create(
                kind=kind, name=name, defaults={"name_ru": ru, "name_en": en, "icon": icon, "order": order * 10}
            )


class Migration(migrations.Migration):
    dependencies = [("videos", "0016_catalog_playlists_music")]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
