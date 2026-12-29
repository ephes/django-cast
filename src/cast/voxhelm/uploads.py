"""Reading audio files piece by piece for Voxhelm's staged uploads."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from django.template.defaultfilters import filesizeformat
from django.utils.translation import gettext as _

from .client import VoxhelmClient
from .exceptions import VoxhelmConnectionError, VoxhelmError

if TYPE_CHECKING:
    from cast.models.audio import Audio

CHUNK_BYTES = 256 * 1024
# File name extension and type under which Voxhelm accepts each format; it knows Opus only as Ogg.
UPLOAD_TYPES = {
    "mp3": ("mp3", "audio/mpeg"),
    "m4a": ("m4a", "audio/mp4"),
    "oga": ("oga", "audio/ogg"),
    "opus": ("ogg", "audio/ogg"),
}
# Voxhelm's refusals of a staged upload. It gives them only after it has looked for the
# job of the same request, so they prove that there is none and a new upload is safe.
UPLOAD_GONE_MESSAGES = (
    "Unknown input.upload_id.",
    "input.upload_id has expired.",
    "input.upload_id has already been attached to a job.",
    "input.upload_id was staged with a different artifact store.",
)


def client_uploads_audio(client: object) -> bool:
    return getattr(client, "upload_audio", False) is True


def upload_is_gone(error: VoxhelmError) -> bool:
    return error.status_code == 400 and any(message in error.detail for message in UPLOAD_GONE_MESSAGES)


def byte_stream(stored: Any) -> Any:
    """The body of an S3 object instead of django-storages' file, which loads all of it into memory by default."""
    s3_object = getattr(stored, "obj", None)
    return stored if s3_object is None else s3_object.get()["Body"]


@dataclass(frozen=True)
class AudioUpload:
    """The file of an audio that Voxhelm gets: the first one in the order of ``audio_formats``."""

    audio: Audio
    audio_format: str
    file: Any
    size: int

    @classmethod
    def for_audio(cls, audio: Audio, *, max_bytes: int) -> AudioUpload:
        """Look at the file without reading it, and refuse one that Voxhelm would not take."""
        audio_format, file = next(iter(audio.uploaded_audio_files), ("", None))
        if file is None:
            raise VoxhelmError(_("The audio has no file."))
        try:
            size = file.storage.size(file.name)
        except Exception as exc:
            raise VoxhelmError(_("The audio file could not be read from the media storage.")) from exc
        if size == 0:
            raise VoxhelmError(_("The audio file is empty."))
        if size > max_bytes:
            raise VoxhelmError(
                _("The audio file is too large to transcribe: %(size)s, allowed are %(limit)s.")
                % {"size": filesizeformat(size), "limit": filesizeformat(max_bytes)}
            )
        return cls(audio, audio_format, file, size)

    @property
    def identity(self) -> dict[str, Any]:
        return {"file": self.file.name, "size": self.size}

    def chunks(self) -> Iterator[bytes]:
        sent = 0
        try:
            with self.file.storage.open(self.file.name, "rb") as stored, closing(byte_stream(stored)) as source:
                while chunk := source.read(CHUNK_BYTES):
                    sent += len(chunk)
                    if sent > self.size:
                        break
                    yield chunk
        except Exception as exc:
            raise VoxhelmError(_("The audio file could not be read from the media storage.")) from exc
        if sent != self.size:
            raise VoxhelmError(_("The audio file changed while it was uploaded. Generate the transcript again."))

    def stage(self, client: VoxhelmClient) -> str:
        extension, content_type = UPLOAD_TYPES[self.audio_format]
        try:
            return client.stage_upload(
                self.chunks(),
                size=self.size,
                filename=f"audio-{self.audio.pk}.{extension}",
                content_type=content_type,
            )
        except VoxhelmConnectionError as exc:
            raise VoxhelmConnectionError(
                _("The audio file (%(size)s) could not be uploaded to Voxhelm: %(message)s")
                % {"size": filesizeformat(self.size), "message": exc}
            ) from exc
        except VoxhelmError as exc:
            if exc.status_code not in {400, 413}:
                raise
            raise VoxhelmError(
                _("Voxhelm does not accept the audio file (%(size)s): %(message)s")
                % {"size": filesizeformat(self.size), "message": refusal_message(exc)}
            ) from exc


def refusal_message(error: VoxhelmError) -> str:
    """The sentence in Voxhelm's JSON answer; a proxy in front of it may answer with a whole page."""
    try:
        return str(json.loads(error.detail)["error"]["message"])
    except (ValueError, LookupError, TypeError):
        return f"HTTP {error.status_code}"
