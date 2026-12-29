"""Wagtail admin URL configuration for posting many photos at once."""

from typing import Any

from django.urls import path

from ..views import photos as views

urlpatterns: list[Any] = [
    path("", views.post_photos, name="index"),
    path("upload/", views.PhotoUploadView.as_view(), name="upload"),
    path("remove/", views.PhotoRemoveView.as_view(), name="remove"),
    path("post/", views.PhotoPostView.as_view(), name="post"),
    path("done/<int:post_id>/", views.photos_posted, name="done"),
]
