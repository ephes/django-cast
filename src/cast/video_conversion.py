"""Turn an uploaded video into an MP4 that every browser plays and that names no place.

This module knows no models, so that a service on another machine could use it as well.
``cast.video_tasks`` calls the converter that ``CAST_VIDEO_CONVERTER`` names.
"""

from __future__ import annotations

import json
import logging
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from threading import Thread
from typing import Any, BinaryIO, Protocol

from .media_probe import input_protocol_args, is_http_media_url, run_media_probe, shown_video_size

try:
    import resource
except ImportError:  # pragma: no cover
    resource = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

HEARTBEAT_SECONDS = 10.0
# A time limit for each conversion: this many times the length of the video, but at least ten minutes.
SECONDS_PER_VIDEO_SECOND = 20
MIN_TIME_LIMIT = 600.0
# Decoder, filters and encoder get this many threads each. More of them need more memory, too.
THREADS = 4
MEMORY_LIMIT = 3 * 1024**3
ERROR_OUTPUT_LIMIT = 4096
# Up to here an H.264 video stays as it is. The conversion itself writes at most 10 Mbit/s.
MAX_BIT_RATE = 12_000_000
# Cameras give 30.02 instead of 30 frames per second.
FPS_TOLERANCE = 0.5
HDR_TRANSFERS = {"arib-std-b67", "smpte2084"}
PROBE_ENTRIES = (
    "format=format_name,duration"
    ":stream=index,codec_type,codec_name,pix_fmt,width,height,sample_aspect_ratio"
    ",color_transfer,avg_frame_rate,bit_rate,duration"
    ":stream_disposition=attached_pic:stream_tags=rotate:stream_side_data=rotation"
)


@dataclass(frozen=True)
class Target:
    """The longer edge in pixels and the frames per second that a converted video has at most."""

    long_edge: int = 1920
    max_fps: int = 30


@dataclass(frozen=True)
class Job:
    source: str  # a local path or an http(s) address
    target: Target
    workdir: Path  # empty, and deleted afterwards
    time_limit: float  # seconds
    alive: Callable[[], bool]  # call it at least once a minute; False: nobody wants the result anymore, so stop


@dataclass(frozen=True)
class Converted:
    path: Path  # an MP4 in the workdir
    width: int
    height: int
    duration: float


class ConversionError(Exception):
    """The conversion failed. ``retry`` tells whether a second attempt could help."""

    def __init__(self, code: str, *, retry: bool = False) -> None:
        super().__init__(code)
        self.code = code
        self.retry = retry


class VideoConverter(Protocol):
    """What the class in ``CAST_VIDEO_CONVERTER`` has to offer. It is created without arguments."""

    def convert(self, job: Job) -> Converted: ...  # pragma: no cover


@dataclass(frozen=True)
class _Probe:
    video: dict[str, Any]
    audio: dict[str, Any] | None
    size: tuple[int, int]  # as shown, so after the rotation
    durations: list[float]  # of the file and of its video, as far as they are known
    is_mp4: bool

    @property
    def is_hdr(self) -> bool:
        return self.video.get("color_transfer") in HDR_TRANSFERS


class FFmpegConverter:
    """Convert on this machine with ``ffmpeg``. A video that fits already is only repacked."""

    def convert(self, job: Job) -> Converted:
        source = _probe(job.source)
        duration = max(source.durations, default=0)
        deadline = time.monotonic() + min(job.time_limit, max(MIN_TIME_LIMIT, SECONDS_PER_VIDEO_SECOND * duration))
        result = job.workdir / "web.mp4"
        command = ["nice", "-n", "10", "ffmpeg", "-hide_banner", "-nostdin", "-nostats", "-loglevel", "error"]
        command += ["-threads", str(THREADS), "-filter_threads", str(THREADS)]
        if is_http_media_url(job.source):
            # The storage may close a connection that waits for the encoder.
            command += ["-reconnect", "1", "-reconnect_on_network_error", "1", "-reconnect_delay_max", "30"]
        command += [*input_protocol_args(job.source), "-i", job.source]
        for stream in filter(None, (source.video, source.audio)):
            command += ["-map", f"0:{stream['index']}"]
        # Without the metadata and the other tracks nothing tells the place.
        command += ["-map_metadata", "-1", "-map_chapters", "-1"]
        if _plays_everywhere(source, job.target):
            # Some cameras write the place into the video stream (SEI, type 6).
            command += ["-c", "copy", "-bsf:v", "filter_units=remove_types=6"]
        else:
            command += ["-vf", _filters(source, job.target), "-threads", str(THREADS)]
            command += ["-c:v", "libx264", "-profile:v", "high", "-preset", "fast", "-crf", "22"]
            command += ["-maxrate", "10M", "-bufsize", "20M", "-c:a", "aac", "-b:a", "160k", "-ac", "2"]
        _run([*command, "-movflags", "+faststart", str(result)], job, deadline)
        return _check(result, source, job.target)


def _probe(source: str) -> _Probe:
    command = ["ffprobe", "-v", "error", "-show_entries", PROBE_ENTRIES, "-of", "json"]
    try:
        output = run_media_probe([*command, *input_protocol_args(source), "-i", source], timeout=60).stdout
        data = json.loads(output)
    except subprocess.TimeoutExpired:
        raise ConversionError("timeout") from None
    except (subprocess.CalledProcessError, ValueError):
        # A storage behind an address may just be out of reach.
        raise ConversionError("not_a_video", retry=is_http_media_url(source)) from None
    streams = data.get("streams", [])
    videos = [
        stream
        for stream in streams
        if stream.get("codec_type") == "video" and not stream.get("disposition", {}).get("attached_pic")
    ]
    size = shown_video_size(videos[0]) if videos else None
    if size is None:
        raise ConversionError("not_a_video")
    # iPhones add spatial audio in a format without a name that ffmpeg cannot read.
    audios = [stream for stream in streams if stream.get("codec_type") == "audio" and _is_known(stream)]
    container = data.get("format", {})
    durations = [_number(part.get("duration")) for part in (container, videos[0])]
    return _Probe(
        video=videos[0],
        audio=audios[0] if audios else None,
        size=size,
        durations=[duration for duration in durations if duration > 0],
        is_mp4="mp4" in container.get("format_name", "").split(","),
    )


def _is_known(stream: dict[str, Any]) -> bool:
    return stream.get("codec_name", "none") not in {"none", "unknown"}


def _number(value: Any) -> float:
    try:
        return float(Fraction(str(value)))
    except (ValueError, ZeroDivisionError):
        return 0.0


def _plays_everywhere(source: _Probe, target: Target) -> bool:
    video = source.video
    return (
        source.is_mp4
        and video.get("codec_name") == "h264"
        and video.get("pix_fmt") == "yuv420p"
        and not source.is_hdr
        and max(source.size) <= target.long_edge
        and 0 < _number(video.get("avg_frame_rate")) <= target.max_fps + FPS_TOLERANCE
        and 0 < _number(video.get("bit_rate")) <= MAX_BIT_RATE
        and (source.audio is None or source.audio["codec_name"] == "aac")
    )


def _filters(source: _Probe, target: Target) -> str:
    # Never larger than the original, and H.264 wants even numbers.
    factor = Fraction(target.long_edge, max(target.long_edge, *source.size))
    width, height = (max(2, int(edge * factor) // 2 * 2) for edge in source.size)
    if not source.is_hdr:
        scale = f"scale={width}:{height}:flags=lanczos:out_range=tv"
    elif " zscale " in _ffmpeg_help("-filters"):
        scale = (
            f"zscale=w={width}:h={height}:t=linear:npl=203,format=gbrpf32le,zscale=p=bt709,"
            "tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv"
        )
    elif "out_transfer" in _ffmpeg_help("-h", "filter=scale"):  # since ffmpeg 8
        scale = f"scale={width}:{height}:out_color_matrix=bt709:out_primaries=bt709:out_transfer=bt709:out_range=tv"
    else:
        # The colors would be pale.
        raise ConversionError("hdr_unsupported")
    return f"fps=fps='min(source_fps,{target.max_fps})',{scale},setsar=1,format=yuv420p"


def _ffmpeg_help(*arguments: str) -> str:
    return run_media_probe(["ffmpeg", "-hide_banner", *arguments]).stdout.decode(errors="replace")


def _run(command: list[str], job: Job, deadline: float) -> None:
    """Run ffmpeg until it ends, the time is up or nobody wants the result anymore."""
    errors = bytearray()
    with subprocess.Popen(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, bufsize=0
    ) as process:
        assert process.stderr is not None
        reader = Thread(target=_keep_tail, args=(process.stderr, errors), daemon=True)
        try:
            _limit_memory(process.pid)
            reader.start()
            while process.poll() is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ConversionError("timeout")
                try:
                    process.wait(timeout=min(HEARTBEAT_SECONDS, remaining))
                except subprocess.TimeoutExpired:
                    if not job.alive():
                        raise ConversionError("canceled") from None
        except BaseException:
            process.kill()
            raise
        reader.join(timeout=5)
    if process.returncode:
        # The address of the source may contain a signature.
        message = errors.decode(errors="replace").replace(job.source, "<source>").strip()
        logger.warning("ffmpeg ended with %s: %s", process.returncode, message)
        raise ConversionError("converter_crashed", retry=True)


def _keep_tail(pipe: BinaryIO, tail: bytearray) -> None:
    try:
        while chunk := pipe.read(ERROR_OUTPUT_LIMIT):
            tail.extend(chunk)
            del tail[:-ERROR_OUTPUT_LIMIT]
    except (OSError, ValueError):
        pass  # closed because the conversion was stopped


def _limit_memory(pid: int) -> None:
    """Let ffmpeg fail instead of the whole server. macOS cannot limit another process."""
    if hasattr(resource, "prlimit"):
        try:
            resource.prlimit(pid, resource.RLIMIT_DATA, (MEMORY_LIMIT, MEMORY_LIMIT))
        except (OSError, ValueError):  # a lower limit is set already, or ffmpeg has ended
            logger.info("Could not limit the memory of ffmpeg.", exc_info=True)


def _check(path: Path, source: _Probe, target: Target) -> Converted:
    try:
        result = _probe(str(path))
    except ConversionError:
        raise ConversionError("bad_result") from None
    duration = max(result.durations, default=0)
    # The file can be a little longer than its video, for example because of another track.
    is_complete = not source.durations or any(
        abs(duration - expected) <= max(1, expected / 100) for expected in source.durations
    )
    if result.video.get("codec_name") != "h264" or max(result.size) > target.long_edge or not is_complete:
        raise ConversionError("bad_result")
    width, height = result.size
    return Converted(path, width, height, duration)
