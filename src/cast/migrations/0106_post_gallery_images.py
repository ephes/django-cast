from django.db import migrations, models


def copy_gallery_images(apps, schema_editor):
    """Give every post the images of its galleries. Copying again adds only what is missing."""
    using = schema_editor.connection.alias
    Post = apps.get_model("cast", "Post")
    link = Post.gallery_images.through
    pairs = (
        Post.objects.using(using)
        .filter(galleries__images__isnull=False)
        .order_by("pk", "galleries__images")
        .values_list("pk", "galleries__images")
        .distinct()
    )
    link.objects.using(using).bulk_create(
        [link(post_id=post_id, image_id=image_id) for post_id, image_id in pairs],
        batch_size=1000,
        ignore_conflicts=True,
    )


class Migration(migrations.Migration):

    dependencies = [
        ("wagtailimages", "0023_add_choose_permissions"),
        ("cast", "0105_post_automatic_visible_date"),
    ]

    operations = [
        migrations.AddField(
            model_name="post",
            name="gallery_images",
            field=models.ManyToManyField(blank=True, related_name="+", to="wagtailimages.image"),
        ),
        migrations.RunPython(copy_gallery_images, migrations.RunPython.noop),
    ]
