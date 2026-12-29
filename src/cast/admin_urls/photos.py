"""Wagtail admin URL configuration for posting many photos at once."""

from typing import Any

from django.urls import path

from ..views import photos as views
from ..views.photos import if_photos_are_turned_on

urlpatterns: list[Any] = [
    path("", if_photos_are_turned_on(views.post_photos), name="index"),
    path("upload/", if_photos_are_turned_on(views.PhotoUploadView.as_view()), name="upload"),
    path("remove/", if_photos_are_turned_on(views.PhotoRemoveView.as_view()), name="remove"),
    path("post/", if_photos_are_turned_on(views.PhotoPostView.as_view()), name="post"),
    path("done/<int:post_id>/", if_photos_are_turned_on(views.photos_posted), name="done"),
]
