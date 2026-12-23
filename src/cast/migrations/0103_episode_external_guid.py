from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('cast', '0102_store_transparent_feed_images'),
    ]

    operations = [
        migrations.AddField(
            model_name='episode',
            name='external_guid',
            field=models.CharField(blank=True, db_default='', default='', help_text='Only for episodes moved from another podcast host: the exact GUID from the old feed. Podcast apps download an episode again when its GUID changes. Leave blank for new episodes.', max_length=2048, verbose_name='External GUID'),
        ),
    ]
