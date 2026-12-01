from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("vault", "0005_merge_original_download_and_visibility"),
    ]

    operations = [
        migrations.AddField(
            model_name="song",
            name="copyright_review_status",
            field=models.CharField(
                choices=[
                    ("unchecked", "Sin verificar"),
                    ("no_match", "Sin coincidencias"),
                    ("match", "Coincidencia"),
                ],
                default="unchecked",
                max_length=12,
            ),
        ),
        migrations.AddField(
            model_name="song",
            name="copyright_checked_file_iv",
            field=models.CharField(blank=True, default="", max_length=32),
        ),
        migrations.AddField(
            model_name="song",
            name="copyright_checked_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="song",
            name="copyright_match_title",
            field=models.CharField(blank=True, default="", max_length=150),
        ),
        migrations.AddField(
            model_name="song",
            name="copyright_match_artist",
            field=models.CharField(blank=True, default="", max_length=150),
        ),
    ]
