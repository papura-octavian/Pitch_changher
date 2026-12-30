"""Export keeps the input's format, cover art, tags, video and subtitles."""
import os
import re
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import Pitch_Changher as app

SINE = ["-f", "lavfi", "-i", "sine=frequency=440:duration=2:sample_rate=48000"]
PICTURE = ["-f", "lavfi", "-i", "color=red:size=64x64:rate=10:duration=2"]


def probe(path):
    """Stream kinds in a file, plus ffmpeg's full description of it."""
    text = subprocess.run(
        [app.get_ffmpeg_path(), "-hide_banner", "-i", str(path)],
        stderr=subprocess.PIPE,
    ).stderr.decode(errors="ignore")
    return re.findall(r"Stream #0:\d+.*?: (Audio|Video|Subtitle|Attachment): (\w+)", text), text


def export(src, **options):
    dst = src.with_name("out" + src.suffix)
    worker = app.ProcessorThread(
        app.JobConfig(str(src), str(dst), options.pop("semitone_shift", 0), **options)
    )
    errors = []
    worker.failed.connect(errors.append)
    worker.run()
    assert not errors, errors[0]
    assert worker.cfg.out_path == str(dst)
    return dst


@pytest.mark.parametrize("ext, codec", [
    (".wav", "pcm_s16le"), (".mp3", "mp3"), (".ogg", "vorbis"),
    (".flac", "flac"), (".m4a", "aac"), (".aac", "aac"),
])
def test_audio_keeps_format(tmp_path, ext, codec):
    src = tmp_path / f"in{ext}"
    encoder = ["-c:a", "libvorbis"] if ext == ".ogg" else []
    app.run_ffmpeg([*SINE, *encoder, str(src)], "make input")
    streams, _ = probe(export(src, gain_db=3.0))
    assert streams == [("Audio", codec)]


@pytest.mark.parametrize("ext", [".mp3", ".m4a", ".flac"])
def test_audio_keeps_cover_and_tags(tmp_path, ext):
    src = tmp_path / f"in{ext}"
    app.run_ffmpeg(
        [*SINE, *PICTURE, "-map", "0:a", "-map", "1:v", "-frames:v", "1", "-c:v", "png",
         "-disposition:v", "attached_pic", "-metadata", "title=My Song", str(src)],
        "make input",
    )
    streams, text = probe(export(src, gain_db=3.0))
    assert ("Video", "png") in streams
    assert "attached pic" in text
    assert "My Song" in text


@pytest.mark.parametrize("ext, subs", [
    (".mp4", "mov_text"), (".mov", "mov_text"), (".mkv", "ass"),
])
def test_video_keeps_container_picture_and_subtitles(tmp_path, ext, subs):
    srt = tmp_path / "lyrics.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nLyrics\n")
    src = tmp_path / f"in{ext}"
    app.run_ffmpeg(
        [*SINE, *PICTURE, "-i", str(srt), "-map", "0", "-map", "1", "-map", "2",
         "-c:v", "mpeg4", "-c:a", "aac", "-c:s", subs, str(src)],
        "make input",
    )
    streams, text = probe(export(src, semitone_shift=-2))
    assert sorted(streams) == [("Audio", "aac"), ("Subtitle", subs), ("Video", "mpeg4")]
    # The subtitle ends after 1 s; the video must not be cut there
    assert "Duration: 00:00:02" in text


@pytest.mark.parametrize("name, expected", [
    ("song.mp3", ".mp3"), ("SONG.M4A", ".m4a"), ("clip.mkv", ".mkv"), ("clip.mp4", ".mp4"),
])
def test_dialog_suggests_input_format(name, expected):
    suffix, file_filter = app.export_format(name)
    assert suffix == expected
    assert f"(*{expected}" in file_filter
