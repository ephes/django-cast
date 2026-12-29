"""Synthetic relation generations and concurrent publication."""

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from django.db import close_old_connections, connection
from django.db.models.signals import m2m_changed

from cast.devdata import create_image
from cast.models import Audio
from cast.post_media import synchronize_post_media


@pytest.mark.django_db(transaction=True)
def test_media_relation_failure_rolls_back_all_updates(pg_editor_actors, post, monkeypatch):
    images = [create_image(), create_image()]
    audios = [Audio.objects.create(user=post.owner, collection=images[0].collection) for _ in range(2)]
    post.images.add(images[0])
    post.audios.add(audios[0])
    wanted = {"image": {images[1].pk}, "audio": {audios[1].pk}}
    monkeypatch.setattr("cast.post_media.media_ids_from_body", lambda *args, **kwargs: wanted)
    updates = []

    def fail_second(sender, instance, action, **kwargs):
        if instance.pk == post.pk and action == "post_add":
            updates.append(sender)
            if len(updates) == 2:
                raise RuntimeError("second relation failed")

    m2m_changed.connect(fail_second, weak=False)
    try:
        with pytest.raises(RuntimeError, match="second relation"):
            synchronize_post_media(post)
    finally:
        m2m_changed.disconnect(fail_second)
    assert len(updates) == 2  # the failure actually followed a successful write
    assert set(post.images.values_list("pk", flat=True)) == {images[0].pk}
    assert set(post.audios.values_list("pk", flat=True)) == {audios[0].pk}
    synchronize_post_media(post)
    assert set(post.images.values_list("pk", flat=True)) == wanted["image"]
    assert set(post.audios.values_list("pk", flat=True)) == wanted["audio"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(connection.vendor != "postgresql", reason="Requires independent publication transactions")
def test_delayed_publication_media_uses_committed_generation(pg_editor_actors):
    """The waiting callback must read the newer body after the editor commits."""
    from django.db import transaction

    from cast.models import Post
    from tests.factories import PostFactory

    _, blog = pg_editor_actors
    image = create_image()
    body = [
        {
            "type": "overview",
            "value": [{"type": "gallery", "value": {"gallery": [{"type": "item", "value": image.pk}]}}],
        }
    ]
    post = PostFactory(owner=blog.owner, parent=blog, title="delayed media", slug="delayed-media", body=body)
    post.gallery_images.clear()
    waiting = threading.Event()

    def delayed_prepare():
        close_old_connections()
        try:

            def observe(execute, sql, params, many, context):
                if "FOR UPDATE" in sql and '"cast_post"' in sql:
                    waiting.set()
                return execute(sql, params, many, context)

            with connection.execute_wrapper(observe):
                synchronize_post_media(post)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            Post.objects.filter(pk=post.pk).update(body=[])
            future = pool.submit(delayed_prepare)
            assert waiting.wait(10)
        future.result(timeout=15)
    assert not post.gallery_images.exists()
