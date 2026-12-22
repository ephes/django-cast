from django.db import migrations, models
from django.db.models.fields.files import FieldFile


def store_transparent_images(apps, schema_editor):
    """Store the feed copy of existing transparent artwork; an original that cannot be read gets none."""
    from cast.models.itunes import store_transparent_feed_image

    # Rows are read as plain values: a model instance with missing dimensions would open its file.
    artworks = apps.get_model("cast", "ItunesArtWork").objects.using(schema_editor.connection.alias)
    original_field = artworks.model._meta.get_field("original")
    storage = artworks.model._meta.get_field("feed_transparent_image").storage
    missing = artworks.filter(feed_transparent_image="").exclude(original="").exclude(feed_image="")
    for pk, original_name in missing.values_list("pk", "original"):
        original = FieldFile(None, original_field, original_name)
        if name := store_transparent_feed_image(original, storage):
            artworks.filter(pk=pk).update(feed_transparent_image=name)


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
        migrations.RunPython(store_transparent_images, migrations.RunPython.noop),
    ]
