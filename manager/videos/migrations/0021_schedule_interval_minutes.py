"""Avto server jadvali: oraliq soat o'rniga daqiqada (masalan, har 50 daqiqada)."""
import django.core.validators
from django.db import migrations, models


def hours_to_minutes(apps, schema_editor):
    Settings = apps.get_model("videos", "AutoProvisionSettings")
    for obj in Settings.objects.all():
        obj.interval_minutes = obj.interval_minutes * 60
        obj.save(update_fields=["interval_minutes"])


def minutes_to_hours(apps, schema_editor):
    Settings = apps.get_model("videos", "AutoProvisionSettings")
    for obj in Settings.objects.all():
        obj.interval_minutes = max(1, round(obj.interval_minutes / 60))
        obj.save(update_fields=["interval_minutes"])


class Migration(migrations.Migration):
    dependencies = [("videos", "0020_load_kino_catalog")]

    operations = [
        migrations.RenameField("autoprovisionsettings", "interval_hours", "interval_minutes"),
        migrations.AlterField(
            model_name="autoprovisionsettings",
            name="interval_minutes",
            field=models.PositiveIntegerField(
                "Har necha daqiqada",
                default=60,
                help_text="Daqiqada: 50 — har 50 daqiqada, 60 — har soatda, 1440 — kuniga bitta yangi server.",
                validators=[
                    django.core.validators.MinValueValidator(10),
                    django.core.validators.MaxValueValidator(43200),
                ],
            ),
        ),
        migrations.RunPython(hours_to_minutes, minutes_to_hours),
    ]
