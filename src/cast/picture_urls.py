"""Optional addresses for the first pictures of a post, see :mod:`cast.page_pictures`."""

from django.urls import path

from .views.page_pictures import picture, poster

app_name = "cast_pictures"

urlpatterns = [
    path("picture/<int:image_id>/<str:signature>/<str:name>", picture, name="picture"),
    path("poster/<int:video_id>/<str:signature>/<str:name>", poster, name="poster"),
]
