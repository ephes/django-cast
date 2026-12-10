from typing import Any
from urllib.parse import urlencode

from django.db import router
from django.template import Context
from django.urls import reverse
from django.utils.functional import cached_property
from wagtail.admin.panels import Panel

from cast.transcripts.generation_status import get_transcript_generation_status_context, transcript_voice_counts


class EpisodeTranscriptStatusPanel(Panel):
    """Display transcript generation status in the episode edit form."""

    class BoundPanel(Panel.BoundPanel):
        template_name = "cast/wagtail/episode_transcript_status_panel.html"

        @cached_property
        def transcript_generation_context(self) -> dict[str, Any]:
            # Read the saved revision, not unsubmitted form values.
            from cast.transcripts.editing import episode_from_latest_revision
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
            return context

        def is_shown(self) -> bool:
            return bool(self.instance.pk)

        def get_context_data(self, parent_context: Context | dict[str, Any] | None = None) -> dict[str, Any]:
            context = super().get_context_data(parent_context)
            context.update(self.transcript_generation_context)
            return context


class EpisodeFeedStatusPanel(Panel):
    """Show which format-specific feeds can include the episode on publication."""

    class BoundPanel(Panel.BoundPanel):
        template_name = "cast/wagtail/episode_feed_status_panel.html"

        def is_shown(self) -> bool:
            # The check describes the saved draft Wagtail binds on GET. A failed
            # submission re-renders unsaved (or historical) form values, so the
            # check stays hidden until the editor saves again.
            return bool(self.instance.pk) and not self.form.is_bound

        def get_context_data(self, parent_context: Context | dict[str, Any] | None = None) -> dict[str, Any]:
            from wagtail.models import Page, PageViewRestriction

            from cast.models.audio import Audio

            context = super().get_context_data(parent_context)
            episode = self.instance
            # Wagtail rebuilds draft and historical revisions without a database
            # alias; route them like the edit view routes its page lookup.
            db = episode._state.db or router.db_for_read(Page, instance=episode)
            audio = episode.podcast_audio
            present = [name for name, _ in audio.uploaded_audio_files] if audio else []
            context.update(
                # Public feeds leave out episodes below a view restriction; read
                # restrictions from the episode's own database, as feeds do.
                restricted=PageViewRestriction.objects.using(db)
                .filter(page__in=Page.objects.using(db).ancestor_of(episode, inclusive=True))
                .exists(),
                available_formats=[name.upper() for name in present],
                missing_formats=[name.upper() for name in Audio.audio_formats if name not in present],
                missing_duration=audio is not None and audio.duration is None,
                missing_cover_alt=bool(episode.cover_image_id and not episode.cover_alt_text.strip()),
            )
            return context
