"""An editor form of the podcast for people who do not know feeds.

A site turns it on in the ``ready()`` method of one of its apps::

    from cast.models import Podcast
    from cast.podcast_form import GuidedPodcastForm

    Podcast.base_form_class = GuidedPodcastForm
"""

from typing import Any

from django.utils.translation import gettext_lazy as _

from .artwork_chooser import artwork_chooser_viewset
from .itunes_categories import ItunesCategoriesField
from .models.index_pages import PodcastForm


class GuidedPodcastForm(PodcastForm):
    """Uploads the cover in a window that checks it, and offers Apple's categories in a list."""

    itunes_artwork_help_text = _("The square image that podcast apps show for your podcast.")

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if "itunes_artwork" in self.fields:
            self.fields["itunes_artwork"].label = _("Podcast cover")
            self.fields["itunes_artwork"].widget = artwork_chooser_viewset.widget_class()
        if "itunes_categories" in self.fields:
            self.fields["itunes_categories"] = ItunesCategoriesField(
                label=_("Categories"),
                help_text=_("People find your podcast under these topics in the apps. One is enough."),
                required=False,
            )

    def clean_itunes_categories(self) -> str:
        if "itunes_categories" in self.changed_data:
            return self.cleaned_data["itunes_categories"]
        return self.instance.itunes_categories  # as it is stored, also in an older notation
