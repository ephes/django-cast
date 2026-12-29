"""The ffmpeg converter: what it changes, what it only repacks and when it gives up."""

import json
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from cast import video_conversion
from cast.video_conversion import ConversionError, FFmpegConverter, Job, Target

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="ffmpeg is not installed"
)
PLACE = "+10.0000-020.0000/"
SEI = "086f3693-b7b3-4f2c-9653-21492feee5b8+N10.0000W020.0000"


def ffmpeg(*arguments):
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", *map(str, arguments)], check=True, timeout=60)


def picture(size, rate, seconds=1):
    return ["-f", "lavfi", "-i", f"testsrc2=s={size}:r={rate}:d={seconds}"]


def streams(path):
    command = ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)]
    return json.loads(subprocess.run(command, check=True, capture_output=True, timeout=60).stdout)


@pytest.fixture
def job(tmp_path):
    workdir = tmp_path / "work"
    workdir.mkdir()

    def create(source, *, alive=lambda: True, time_limit=60, **target):
        return Job(str(source), Target(**target), workdir, time_limit, alive)

    return create


def video_stream(**changes):
    stream = {
        "index": 0,
        "codec_type": "video",
        "codec_name": "h264",
        "pix_fmt": "yuv420p",
        "width": 1920,
        "height": 1080,
        "avg_frame_rate": "30/1",
        "bit_rate": "8000000",
        "duration": "10",
    }
    return {**stream, **changes}


AUDIO = {"index": 1, "codec_type": "audio", "codec_name": "aac"}


@pytest.fixture
def programs(monkeypatch):
    """Stand-ins for ffprobe and ffmpeg. The first file ffprobe reads is the source, the next the result."""

    class Programs:
        help = ""

        def source(self, *streams, name="mov,mp4,m4a", duration="10"):
            result = {"streams": [video_stream(width=1280, height=720)], "format": {"duration": duration}}
            self.files = [{"streams": streams, "format": {"format_name": name, "duration": duration}}, result]

        def probe(self, command, *, timeout=30):
            if command[0] == "ffmpeg":
                return SimpleNamespace(stdout=self.help.encode())
            found = self.files.pop(0)
            if isinstance(found, Exception):
                raise found
            return SimpleNamespace(stdout=json.dumps(found).encode())

        def run(self, command, job, deadline):
            self.command = command
            self.seconds = deadline - time.monotonic()

    fake = Programs()
    fake.source(video_stream(), AUDIO)
    monkeypatch.setattr(video_conversion, "run_media_probe", fake.probe)
    monkeypatch.setattr(video_conversion, "_run", fake.run)
    return fake


@needs_ffmpeg
def test_a_large_fast_video_becomes_smaller_and_loses_the_place(tmp_path, job):
    source = tmp_path / "phone.mov"
    sound = ["-f", "lavfi", "-i", "sine=d=1"]
    place = ["-metadata", f"location={PLACE}", "-movflags", "use_metadata_tags"]
    ffmpeg(*picture("640x360", 60), *sound, "-pix_fmt", "yuv420p", "-c:a", "aac", *place, source)
    assert b"+10.0000" in source.read_bytes()

    result = FFmpegConverter().convert(job(source, long_edge=320))

    data = streams(result.path)
    assert [stream["codec_name"] for stream in data["streams"]] == ["h264", "aac"]
    assert (result.width, result.height) == (320, 180)
    assert data["streams"][0]["avg_frame_rate"] == "30/1"
    assert result.duration == pytest.approx(1, abs=0.1)
    assert b"+10.0000" not in result.path.read_bytes()


@needs_ffmpeg
def test_a_portrait_hdr_video_becomes_an_upright_one_with_normal_colors(tmp_path, job):
    colors = "format=yuv420p10le,setparams=color_primaries=bt2020:color_trc=arib-std-b67:colorspace=bt2020nc"
    encoder = ["-c:v", "libx265", "-x265-params", "log-level=error", "-preset", "ultrafast"]
    ffmpeg(*picture("640x360", 30), "-vf", colors, *encoder, tmp_path / "flat.mov")
    ffmpeg("-display_rotation", "90", "-i", tmp_path / "flat.mov", "-c", "copy", tmp_path / "hdr.mov")

    result = FFmpegConverter().convert(job(tmp_path / "hdr.mov", long_edge=320))

    [stream] = streams(result.path)["streams"]
    assert (stream["width"], stream["height"]) == (result.width, result.height) == (180, 320)
    assert (stream["pix_fmt"], stream["color_transfer"], stream["color_primaries"]) == ("yuv420p", "bt709", "bt709")
    assert "side_data_list" not in stream


@needs_ffmpeg
def test_a_fitting_video_is_only_repacked_but_loses_the_place(tmp_path, job):
    source = tmp_path / "fits.mp4"
    place = ["-metadata", f"location={PLACE}", "-movflags", "use_metadata_tags"]
    ffmpeg(
        *picture("320x180", 30), "-pix_fmt", "yuv420p", "-bsf:v", f"h264_metadata=sei_user_data={SEI}", *place, source
    )
    assert b"N10.0000W020" in source.read_bytes()

    result = FFmpegConverter().convert(job(source))

    content = result.path.read_bytes()
    assert b"+10.0000" not in content and b"N10.0000W020" not in content
    assert (result.width, result.height, streams(result.path)["streams"][0]["codec_name"]) == (320, 180, "h264")


@needs_ffmpeg
def test_a_cut_off_file_is_not_published(tmp_path, job):
    ffmpeg(*picture("320x180", 30, 4), "-pix_fmt", "yuv420p", "-movflags", "+faststart", tmp_path / "whole.mp4")
    content = (tmp_path / "whole.mp4").read_bytes()
    (tmp_path / "cut.mp4").write_bytes(content[: len(content) // 2])

    with pytest.raises(ConversionError) as error:
        FFmpegConverter().convert(job(tmp_path / "cut.mp4"))

    assert (error.value.code, error.value.retry) == ("bad_result", False)


@needs_ffmpeg
def test_a_file_without_a_video_is_refused(tmp_path, job):
    (tmp_path / "text.mp4").write_text("no video")
    with pytest.raises(ConversionError, match="not_a_video"):
        FFmpegConverter().convert(job(tmp_path / "text.mp4"))


def test_a_fitting_video_is_copied(programs, job):
    FFmpegConverter().convert(job("in.mov"))
    assert programs.command[:4] == ["nice", "-n", "10", "ffmpeg"]
    assert "copy" in programs.command and "libx264" not in programs.command


@pytest.mark.parametrize(
    "changes",
    [
        {"codec_name": "hevc"},
        {"pix_fmt": "yuv420p10le"},
        {"width": 3840, "height": 2160},
        {"avg_frame_rate": "60/1"},
        {"avg_frame_rate": "0/0"},
        {"bit_rate": "20000000"},
        {"bit_rate": "N/A"},
    ],
    ids=lambda changes: "-".join(f"{key}={value}" for key, value in changes.items()),
)
def test_every_other_video_is_encoded(programs, job, changes):
    programs.source(video_stream(**changes))
    FFmpegConverter().convert(job("in.mov"))
    assert "libx264" in programs.command and "copy" not in programs.command


def test_avi_and_other_sound_are_encoded(programs, job):
    programs.source(video_stream(), AUDIO, name="avi")
    FFmpegConverter().convert(job("in.avi"))
    assert "libx264" in programs.command

    programs.source(video_stream(), {**AUDIO, "codec_name": "pcm_s16le"})
    FFmpegConverter().convert(job("in.mov"))
    assert "libx264" in programs.command


@pytest.mark.parametrize(
    "changes, scaled",
    [
        ({"width": 3840, "height": 2160}, "scale=1920:1080:"),
        ({"width": 3840, "height": 2160, "side_data_list": [{"rotation": -90}]}, "scale=1080:1920:"),
        ({"width": 2880, "height": 3840}, "scale=1440:1920:"),
        ({"width": 641, "height": 481}, "scale=640:480:"),
        ({"width": 1440, "height": 1080, "sample_aspect_ratio": "4:3"}, "scale=1920:1080:"),
    ],
    ids=["4k", "portrait", "3-to-4", "small-and-odd", "wide-pixels"],
)
def test_the_longer_edge_counts_and_nothing_grows(programs, job, changes, scaled):
    programs.source(video_stream(codec_name="hevc", **changes))
    FFmpegConverter().convert(job("in.mov"))
    assert scaled in programs.command[programs.command.index("-vf") + 1]


@pytest.mark.parametrize(
    "known, expected",
    [(" ..C zscale  V->V", "zscale=w=1920"), ("  out_transfer  <int>", "out_transfer=bt709")],
    ids=["zscale", "ffmpeg-8"],
)
def test_hdr_uses_what_ffmpeg_offers(programs, job, known, expected):
    programs.source(video_stream(codec_name="hevc", color_transfer="smpte2084"))
    programs.help = known
    FFmpegConverter().convert(job("in.mov"))
    assert expected in programs.command[programs.command.index("-vf") + 1]


def test_hdr_is_never_converted_to_pale_colors(programs, job):
    programs.source(video_stream(color_transfer="arib-std-b67"))
    with pytest.raises(ConversionError) as error:
        FFmpegConverter().convert(job("in.mov"))
    assert (error.value.code, error.value.retry) == ("hdr_unsupported", False)


def test_covers_and_unreadable_sound_are_left_out(programs, job):
    cover = video_stream(index=0, codec_name="mjpeg", disposition={"attached_pic": 1})
    spatial = {"index": 2, "codec_type": "audio"}
    programs.source(cover, video_stream(index=1), spatial, {**AUDIO, "index": 3})
    FFmpegConverter().convert(job("in.mov"))
    maps = [programs.command[at + 1] for at, part in enumerate(programs.command) if part == "-map"]
    assert maps == ["0:1", "0:3"]


@pytest.mark.parametrize(
    "duration, limit, seconds", [("10", 14400, 600), ("120", 14400, 2400), ("7200", 14400, 14400), ("120", 300, 300)]
)
def test_the_time_limit_follows_the_length(programs, job, duration, limit, seconds):
    programs.source(video_stream(duration=duration), duration=duration)
    FFmpegConverter().convert(job("in.mov", time_limit=limit))
    assert programs.seconds == pytest.approx(seconds, abs=1)


def test_an_address_may_lose_its_connection(programs, job):
    FFmpegConverter().convert(job("https://media.example.com/in.mov?signature=secret"))
    assert "-reconnect" in programs.command

    programs.files = [subprocess.CalledProcessError(1, "ffprobe")]
    with pytest.raises(ConversionError) as error:
        FFmpegConverter().convert(job("https://media.example.com/in.mov"))
    assert (error.value.code, error.value.retry) == ("not_a_video", True)


def test_a_slow_probe_is_a_timeout(programs, job):
    programs.files = [subprocess.TimeoutExpired("ffprobe", 60)]
    with pytest.raises(ConversionError, match="timeout"):
        FFmpegConverter().convert(job("in.mov"))


@pytest.mark.parametrize(
    "result",
    [
        subprocess.CalledProcessError(1, "ffprobe"),
        {"streams": [video_stream(codec_name="hevc")]},
        {"streams": [video_stream(width=3840)]},
        {"streams": [video_stream(duration="5")]},
    ],
    ids=["unreadable", "codec", "size", "length"],
)
def test_a_wrong_result_is_refused(programs, job, result):
    programs.files[1] = result
    with pytest.raises(ConversionError, match="bad_result"):
        FFmpegConverter().convert(job("in.mov"))


def run(script, job, *, seconds=30):
    video_conversion._run([sys.executable, "-c", script], job, time.monotonic() + seconds)


def test_a_closed_pipe_ends_the_reader(tmp_path):
    with (tmp_path / "pipe").open("wb+") as pipe:
        pass
    video_conversion._keep_tail(pipe, bytearray())


def test_a_file_with_sound_only_is_refused(programs, job):
    programs.source(AUDIO)
    with pytest.raises(ConversionError, match="not_a_video"):
        FFmpegConverter().convert(job("in.mp4"))


def test_a_crash_is_logged_without_the_address(job, caplog):
    source = "https://media.example.com/in.mov?signature=secret"
    with pytest.raises(ConversionError) as error:
        run(f"import sys; sys.stderr.write('x' * 100000 + ' bad file {source}'); sys.exit(3)", job(source))
    assert (error.value.code, error.value.retry) == ("converter_crashed", True)
    assert "ended with 3" in caplog.text and "bad file <source>" in caplog.text
    assert "secret" not in caplog.text and len(caplog.text) < 5000


@pytest.mark.parametrize("reason", ["canceled", "timeout"])
def test_ffmpeg_ends_when_it_is_canceled_or_too_slow(job, monkeypatch, tmp_path, reason):
    """The process is gone, not only forgotten."""
    processes = []

    class Popen(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            processes.append(self)

    monkeypatch.setattr(video_conversion.subprocess, "Popen", Popen)
    monkeypatch.setattr(video_conversion, "HEARTBEAT_SECONDS", 0.05)
    signs_of_life = iter([True, True, reason == "timeout"])
    with pytest.raises(ConversionError, match=reason):
        run(
            "import time; time.sleep(60)",
            job("in.mov", alive=lambda: next(signs_of_life, True)),
            seconds=30 if reason == "canceled" else 0.5,
        )
    [process] = processes
    assert process.returncode == -9


def test_the_memory_of_ffmpeg_is_limited(monkeypatch):
    limits = []
    fake = SimpleNamespace(RLIMIT_DATA=2, prlimit=lambda *arguments: limits.append(arguments))
    monkeypatch.setattr(video_conversion, "resource", fake)
    video_conversion._limit_memory(42)
    assert limits == [(42, 2, (video_conversion.MEMORY_LIMIT,) * 2)]

    def refuse(*arguments):
        raise PermissionError

    fake.prlimit = refuse
    video_conversion._limit_memory(42)  # a lower limit of the service stays

    monkeypatch.setattr(video_conversion, "resource", SimpleNamespace())
    video_conversion._limit_memory(42)  # macOS
