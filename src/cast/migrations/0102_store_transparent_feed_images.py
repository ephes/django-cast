from django.db import migrations
from django.db.models.fields.files import FieldFile


def store_transparent_images(apps, schema_editor):
    """Store the feed copy of existing transparent artwork; an original that cannot be read gets none."""
    from cast.models.itunes import store_transparent_feed_image

    # Rows are read as plain values: a model instance with missing dimensions would open its file.
    artworks = apps.get_model("cast", "ItunesArtWork").objects.using(schema_editor.connection.alias)
    original_field = artworks.model._meta.get_field("original")
    storage = artworks.model._meta.get_field("feed_transparent_image").storage
    missing = artworks.filter(feed_transparent_image="").exclude(original="").exclude(feed_image="")
    # Read completely first, so that no query stays open during the storage calls.
    for row in list(missing.values("pk", "original", "feed_image", "feed_transparent_image", "modified")):
        original = FieldFile(None, original_field, row["original"])
        if name := store_transparent_feed_image(original, storage):
            # The site may be running: artwork that was saved in the meantime keeps what that save stored.
            artworks.filter(**row).update(feed_transparent_image=name)


class Migration(migrations.Migration):
    # Copying can take long on a slow media storage. Without a transaction it locks nothing for the
    # running site; rows that already have a copy are skipped if the migration is run again.
    atomic = False

    dependencies = [
        ("cast", "0101_itunesartwork_feed_transparent_image"),
    ]

    operations = [
        migrations.RunPython(store_transparent_images, migrations.RunPython.noop),
    ]
