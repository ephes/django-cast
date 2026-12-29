from functools import cached_property
from typing import Any
from urllib.parse import urlencode

from django.db import router
from django.template import Context
from django.urls import reverse
from django.utils.html import format_html
from wagtail.admin.panels import FieldPanel, Panel

from cast import appsettings
from cast.transcripts.generation_status import get_transcript_generation_status_context, transcript_voice_counts


class VisibleDatePanel(FieldPanel):
    """Send the date the editor was shown along, so that the form can tell whether it was changed.

    Django compares fields with a callable default to a hidden initial value, which
    Wagtail's panel does not render. The value has the format of the visible input,
    because that one has no seconds.
    """

    class BoundPanel(FieldPanel.BoundPanel):
        def get_context_data(self, parent_context: Context | dict[str, Any] | None = None) -> dict[str, Any]:
            context = super().get_context_data(parent_context)
            field = self.bound_field
            if field is None:
                return context
            if self.form.is_bound:
                shown = self.form.data.get(field.html_initial_name)
            else:
                shown = field.field.widget.format_value(field.value())
            if shown is not None:
                context["rendered_field"] += format_html(
                    '<input type="hidden" name="{}" value="{}">', field.html_initial_name, shown
                )
            return context


class EpisodeTranscriptStatusPanel(Panel):
    """Display transcript generation status in the episode edit form."""

    class BoundPanel(Panel.BoundPanel):
        template_name = "cast/wagtail/episode_transcript_status_panel.html"

        @cached_property
        def transcript_generation_context(self) -> dict[str, Any]:
            # Read the saved revision, not unsubmitted form values.
            from cast.transcripts.editing import episode_from_latest_revision
            from cast.views.outdated import outdated_transcript_context
            from cast.views.voxhelm import generation_available, get_generation_readiness

            episode = episode_from_latest_revision(self.instance) if self.instance.pk else self.instance
            audio = getattr(episode, "podcast_audio", None)
            context: dict[str, Any] = {"transcript_audio": audio}
            if audio is None:
                return context
            context.update(get_transcript_generation_status_context(audio=audio))
            context["upload_transcript_url"] = reverse("cast-transcript:add") + "?" + urlencode({"audio": audio.pk})
            context["generate_transcript_url"] = reverse("cast-voxhelm:generate_episode", args=(episode.pk,))
            context["can_generate_transcript"] = generation_available(request=self.request, audio=audio)
            context["transcript_status_url"] = reverse("cast-voxhelm:status_audio", args=(audio.pk,))
            if context["can_generate_transcript"]:
                context.update(get_generation_readiness(request=self.request, audio=audio, episode=episode))
            if hasattr(audio, "transcript"):
                context["transcript"] = audio.transcript
                context["transcript_voices"] = transcript_voice_counts(audio.transcript)
                generate_url = context["generate_transcript_url"]
                context.update(outdated_transcript_context(self.request, audio, generate_url=generate_url))
            return context

        def is_shown(self) -> bool:
            return bool(self.instance.pk)

        def get_context_data(self, parent_context: Context | dict[str, Any] | None = None) -> dict[str, Any]:
            context = super().get_context_data(parent_context)
            context.update(self.transcript_generation_context)
            return context


def excluded_from_public_feeds(episode: Any) -> bool:
    """Return whether a view restriction on the episode or an ancestor keeps it out of public feeds."""
    from wagtail.models import Page, PageViewRestriction

    # Feeds read restrictions from their own database. Wagtail can rebuild draft
    # and historical revisions without an alias; route those exactly like the
    # edit view's own Page lookup (no hints).
    db = episode._state.db or router.db_for_read(Page)
    ancestors = Page.objects.using(db).ancestor_of(episode, inclusive=True)
    return PageViewRestriction.objects.using(db).filter(page__in=ancestors).exists()


class EpisodeFeedStatusPanel(Panel):
    """Show which format-specific feeds can include the episode on publication."""

    class BoundPanel(Panel.BoundPanel):
        template_name = "cast/wagtail/episode_feed_status_panel.html"

        def is_shown(self) -> bool:
            # The check describes the saved draft Wagtail binds on GET. A failed
            # submission re-renders unsaved (or historical) form values, so the
            # check stays hidden until the editor is opened again.
            return bool(self.instance.pk) and not self.form.is_bound

        def get_context_data(self, parent_context: Context | dict[str, Any] | None = None) -> dict[str, Any]:
            from cast.models.audio import Audio

            context = super().get_context_data(parent_context)
            episode = self.instance
            audio = episode.podcast_audio
            present = [name for name, _ in audio.uploaded_audio_files] if audio else []
            if present and appsettings.CAST_FEED_ALL_EPISODES:
                present = Audio.audio_formats  # every feed takes the file there is
            context.update(
                restricted=excluded_from_public_feeds(episode),
                available_formats=[name.upper() for name in present],
                missing_formats=[name.upper() for name in Audio.audio_formats if name not in present],
                missing_duration=audio is not None and audio.duration is None,
                missing_cover_alt=bool(episode.cover_image_id and not episode.cover_alt_text.strip()),
            )
            return context
