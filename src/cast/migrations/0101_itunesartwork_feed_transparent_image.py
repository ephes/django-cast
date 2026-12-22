from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("cast", "0100_newsletter_full_post_and_consent"),
    ]

    operations = [
        migrations.AddField(
            model_name="itunesartwork",
            name="feed_transparent_image",
            field=models.FileField(blank=True, default="", editable=False, upload_to="cast_images/itunes_artwork/feed"),
        ),
    ]
