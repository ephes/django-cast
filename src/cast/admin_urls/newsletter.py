"""Wagtail admin URL configuration for sending a post as a newsletter."""

from typing import Any

from django.urls import path

from ..views import newsletter_admin as views

urlpatterns: list[Any] = [
    path("post/<int:post_id>/", views.post_newsletter, name="post"),
]
