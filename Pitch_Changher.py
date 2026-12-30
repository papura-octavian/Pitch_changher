"""
PitchShifter — Windows and Linux

- Load MP3/WAV/OGG/FLAC/M4A/AAC or MP4/MOV/MKV
- Shift pitch by semitones (±24) or tones (±12)
- Raise/lower volume in dB or auto-normalize loudness, with a peak limiter
  so boosted audio never clips
- Export in the same format as the input: audio keeps its cover art and tags,
  video keeps its picture and subtitles

Install in venv:
    python -m pip install --upgrade pip setuptools wheel
    pip install -r requirements.txt

FFmpeg is looked up in ./ffmpeg/<os>/ next to the app, then in PATH.
Run scripts/get_ffmpeg.py to download a bundled copy.
"""
from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
import tempfile
import traceback
from dataclasses import dataclass
from typing import Optional

import numpy as np
import librosa
import soundfile as sf
from scipy.ndimage import minimum_filter1d, uniform_filter1d
from scipy.signal import lfilter, resample_poly

from PySide6.QtCore import Qt, QThread, Signal, Slot
from PySide6.QtGui import QColor, QDragEnterEvent, QDropEvent, QIcon, QMouseEvent, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QGridLayout,
    QPushButton,
    QLabel,
    QFileDialog,
    QSlider,
    QDoubleSpinBox,
    QComboBox,
    QProgressBar,
    QMessageBox,
    QFrame,
)

SUPPORTED_AUDIO_EXTS = {".wav", ".mp3", ".ogg", ".flac", ".m4a", ".aac"}
SUPPORTED_VIDEO_EXTS = {".mp4", ".mov", ".mkv"}

# Formats libsndfile can decode directly; everything else goes through ffmpeg
_DIRECT_DECODE_EXTS = {".wav", ".flac", ".ogg"}

# ffmpeg encoder settings per audio output format (.wav is written directly)
_AUDIO_ENCODERS = {
    ".mp3": ["-c:a", "libmp3lame", "-q:a", "2"],
    ".m4a": ["-c:a", "aac", "-b:a", "256k"],
    ".aac": ["-c:a", "aac", "-b:a", "256k"],
    ".ogg": ["-c:a", "libvorbis", "-q:a", "6"],
    ".flac": ["-c:a", "flac"],
}
# Audio formats where ffmpeg can copy the embedded cover art
_COVER_ART_EXTS = {".mp3", ".m4a", ".flac"}

MAX_SHIFT_SEMITONES = 24

MIN_GAIN_DB = -12
MAX_GAIN_DB = 24
# Auto-normalize target, same loudness streaming services aim for
TARGET_LOUDNESS_LUFS = -14.0
# Peak ceiling after a volume change; the 1 dB margin keeps MP3/AAC
# encoding from pushing peaks over full scale
LIMITER_CEILING_DB = -1.0

_ffmpeg_path: Optional[str] = None


def get_ffmpeg_path() -> str:
    """Get path to ffmpeg executable, preferring a bundled copy (cached)."""
    global _ffmpeg_path
    if _ffmpeg_path is not None:
        return _ffmpeg_path

    is_windows = platform.system().lower() == "windows"
    subdir = "windows" if is_windows else "linux"
    exe = "ffmpeg.exe" if is_windows else "ffmpeg"

    candidates = []
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        # Installed layout: ffmpeg/ next to the executable
        candidates.append(os.path.join(exe_dir, "ffmpeg", subdir, exe))
        # AppImage layout: usr/bin/PitchShifter with ffmpeg/ in usr/
        candidates.append(os.path.join(exe_dir, "..", "ffmpeg", subdir, exe))
        # Onefile bundles extracted to _MEIPASS
        if hasattr(sys, "_MEIPASS"):
            candidates.append(os.path.join(sys._MEIPASS, "ffmpeg", subdir, exe))
    else:
        base_dir = os.path.dirname(os.path.abspath(__file__))
        candidates.append(os.path.join(base_dir, "ffmpeg", subdir, exe))

    for cand in candidates:
        cand = os.path.normpath(cand)
        if os.path.isfile(cand) and (is_windows or os.access(cand, os.X_OK)):
            _ffmpeg_path = cand
            return cand

    _ffmpeg_path = shutil.which("ffmpeg") or "ffmpeg"
    return _ffmpeg_path


def run_ffmpeg(args: list[str], action: str) -> None:
    """Run ffmpeg with the given arguments, raising on failure."""
    creationflags = 0
    if os.name == "nt":
        creationflags = subprocess.CREATE_NO_WINDOW
    proc = subprocess.run(
        [get_ffmpeg_path(), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=creationflags,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"ffmpeg {action} failed:\n" + proc.stderr.decode(errors="ignore")
        )


def export_format(in_path: str) -> tuple[str, str]:
    """Suffix and save-dialog filter for exporting a file: its own format first."""
    ext = os.path.splitext(in_path)[1].lower()
    if ext in SUPPORTED_VIDEO_EXTS:
        kind, others = "Video", [".mp4"]
    else:
        kind, others = "Audio", [".mp3", ".wav", ".m4a", ".flac", ".ogg", ".aac"]
    patterns = [ext] + [e for e in others if e != ext]
    return ext, f"{kind} ({' '.join('*' + e for e in patterns)})"


def _db_to_amp(db: float) -> float:
    return float(10.0 ** (db / 20.0))


def _k_weighting(sr: int) -> list[tuple[np.ndarray, np.ndarray]]:
    """BS.1770 K-weighting (high shelf + high pass) for any sample rate."""
    # High shelf modelling the acoustic effect of the head
    k = np.tan(np.pi * 1681.974450955533 / sr)
    q = 0.7071752369554196
    vh = 10.0 ** (3.999843853973347 / 20.0)
    vb = vh ** 0.4996667741545416
    a0 = 1.0 + k / q + k * k
    shelf = (
        np.array([vh + vb * k / q + k * k, 2.0 * (k * k - vh),
                  vh - vb * k / q + k * k]) / a0,
        np.array([1.0, 2.0 * (k * k - 1.0) / a0, (1.0 - k / q + k * k) / a0]),
    )
    # RLB high pass
    k = np.tan(np.pi * 38.13547087602444 / sr)
    q = 0.5003270373238773
    a0 = 1.0 + k / q + k * k
    highpass = (
        np.array([1.0, -2.0, 1.0]),
        np.array([1.0, 2.0 * (k * k - 1.0) / a0, (1.0 - k / q + k * k) / a0]),
    )
    return [shelf, highpass]


def integrated_loudness(y: np.ndarray, sr: int) -> float:
    """Integrated loudness (LUFS, ITU-R BS.1770) of a (channels, samples) signal.

    Returns -inf for silence.
    """
    z = np.asarray(y, dtype=np.float64)
    for b, a in _k_weighting(sr):
        z = lfilter(b, a, z, axis=1)
    power = np.sum(z * z, axis=0)  # all channels weighted 1.0 (mono/stereo)

    # 400 ms blocks with 75% overlap, via a running sum of the power
    step = max(1, int(round(0.1 * sr)))
    block = 4 * step
    if power.size < block:
        energies = np.array([power.mean()]) if power.size else np.zeros(0)
    else:
        csum = np.concatenate(([0.0], np.cumsum(power)))
        starts = np.arange(0, power.size - block + 1, step)
        energies = (csum[starts + block] - csum[starts]) / block

    def to_lufs(e: np.ndarray | float) -> np.ndarray | float:
        return -0.691 + 10.0 * np.log10(np.maximum(e, 1e-20))

    # Absolute gate at -70 LUFS, then relative gate 10 LU below the gated mean
    energies = energies[to_lufs(energies) > -70.0]
    if energies.size == 0:
        return float("-inf")
    rel_gate = to_lufs(energies.mean()) - 10.0
    energies = energies[to_lufs(energies) > rel_gate]
    return float(to_lufs(energies.mean()))


def true_peak_envelope(y: np.ndarray, chunk: int = 1 << 18) -> np.ndarray:
    """Per-sample true peak across all channels.

    The waveform between samples can swing higher than the samples
    themselves, so peaks are measured on a 4x oversampled copy, built in
    chunks to keep memory low on long files.
    """
    n = y.shape[1]
    env = np.max(np.abs(y), axis=0).astype(np.float64)
    pad = 32  # longer than the resampling filter, so chunk edges are exact
    for start in range(0, n, chunk):
        lo, hi = max(0, start - pad), min(n, start + chunk + pad)
        up = np.abs(resample_poly(y[:, lo:hi], 4, 1, axis=1))
        up = up.max(axis=0).reshape(-1, 4).max(axis=1)
        seg = env[start:start + chunk]
        np.maximum(seg, up[start - lo:start - lo + seg.size], out=seg)
    return env


def limit_peaks(
    y: np.ndarray, sr: int, peak: Optional[np.ndarray] = None,
    ceiling_db: float = LIMITER_CEILING_DB,
) -> np.ndarray:
    """Look-ahead true-peak limiter: keeps peaks <= ceiling without hard clipping.

    `peak` is y's true_peak_envelope, if already known. The gain needed at
    each sample is spread with a minimum filter and then smoothed with a
    moving average of the same width, so the gain ramps down before a peak
    and back up after it instead of flattening the wave.
    """
    ceiling = _db_to_amp(ceiling_db)
    if y.shape[1] == 0:
        return y
    if peak is None:
        peak = true_peak_envelope(y)
    if peak.max() <= ceiling:
        return y
    needed = np.minimum(1.0, ceiling / np.maximum(peak, 1e-12))
    # ±15 ms: wide enough that the gain stays steady across one cycle of
    # low bass, so the limiter doesn't modulate (distort) the waveform
    width = 2 * max(1, int(sr * 0.015)) + 1
    gain = minimum_filter1d(needed, size=width, mode="nearest")
    gain = uniform_filter1d(gain, size=width, mode="nearest")
    # The averaged gain is already <= needed everywhere; clip only guards
    # against floating point rounding
    return np.clip(y * gain, -ceiling, ceiling)


def apply_volume(y: np.ndarray, sr: int, gain_db: float, normalize: bool) -> tuple[np.ndarray, float]:
    """Apply a dB gain (or loudness normalization) followed by the limiter.

    Returns the processed signal and the gain that was applied, in dB.
    """
    # The envelope scales with the gain, so it is measured only once
    peak = true_peak_envelope(y)

    def amplify(db: float) -> np.ndarray:
        amp = _db_to_amp(db)
        return limit_peaks(y * amp, sr, peak * amp)

    if not normalize:
        return amplify(gain_db), gain_db

    loudness = integrated_loudness(y, sr)
    if not np.isfinite(loudness):
        return y, 0.0  # silence: nothing to normalize
    gain_db = float(np.clip(TARGET_LOUDNESS_LUFS - loudness, -MAX_GAIN_DB, MAX_GAIN_DB))
    # Limiting heavy peaks lowers the loudness a bit; top it back up
    out = amplify(gain_db)
    for _ in range(2):
        shortfall = TARGET_LOUDNESS_LUFS - integrated_loudness(out, sr)
        if shortfall < 0.3 or gain_db >= MAX_GAIN_DB:
            break
        gain_db = min(gain_db + shortfall, MAX_GAIN_DB)
        out = amplify(gain_db)
    return out, gain_db


@dataclass
class JobConfig:
    in_path: str
    out_path: str
    semitone_shift: float
    sr: Optional[int] = None
    gain_db: float = 0.0
    normalize: bool = False


class ProcessorThread(QThread):
    progressed = Signal(int)
    finished_ok = Signal(str)
    failed = Signal(str)

    def __init__(self, cfg: JobConfig):
        super().__init__()
        self.cfg = cfg
        self.applied_gain_db: Optional[float] = None

    def run(self) -> None:  # type: ignore[override]
        try:
            self.progressed.emit(5)
            ext = os.path.splitext(self.cfg.in_path)[1].lower()
            if ext in SUPPORTED_VIDEO_EXTS:
                self._process_video()
            elif ext in SUPPORTED_AUDIO_EXTS:
                self._process_audio(self.cfg.in_path, self.cfg.out_path)
            else:
                raise RuntimeError(f"Unsupported file extension: {ext}")
            self.progressed.emit(100)
            self.finished_ok.emit(self.cfg.out_path)
        except Exception as e:
            tb = traceback.format_exc()
            self.failed.emit(f"Error: {e}\n\n{tb}")

    # --- helpers ---
    def _load_audio(self, in_audio_path: str) -> tuple[np.ndarray, int]:
        """Load audio as (channels, samples), decoding via ffmpeg when needed."""
        ext = os.path.splitext(in_audio_path)[1].lower()
        tmp_decoded = None
        src = in_audio_path
        if ext not in _DIRECT_DECODE_EXTS:
            # Decode compressed formats with the bundled ffmpeg so we don't
            # depend on system codecs being installed
            fd, tmp_decoded = tempfile.mkstemp(suffix=".wav")
            os.close(fd)
            run_ffmpeg(
                ["-y", "-i", in_audio_path, "-vn", "-acodec", "pcm_s16le", tmp_decoded],
                "decode audio",
            )
            src = tmp_decoded
        try:
            y, sr = librosa.load(src, sr=self.cfg.sr, mono=False)
        finally:
            if tmp_decoded:
                os.remove(tmp_decoded)
        return np.atleast_2d(y), int(sr)

    def _process_audio(self, in_audio_path: str, out_audio_path: str) -> None:
        self.progressed.emit(10)

        y, sr = self._load_audio(in_audio_path)
        self.progressed.emit(30)

        if self.cfg.semitone_shift != 0:
            # Pad very short signals so the STFT inside pitch_shift has enough
            # samples, then trim back to the original length
            n = y.shape[1]
            if n < 2048:
                y = np.pad(y, ((0, 0), (0, 2048 - n)))
            y = librosa.effects.pitch_shift(
                y, sr=sr, n_steps=self.cfg.semitone_shift
            )[:, :n]
        self.progressed.emit(55)

        if self.cfg.normalize or self.cfg.gain_db != 0:
            y, self.applied_gain_db = apply_volume(
                y, sr, self.cfg.gain_db, self.cfg.normalize
            )
        Y = y.T if y.shape[0] > 1 else y[0]

        self.progressed.emit(70)

        out_ext = os.path.splitext(out_audio_path)[1].lower()
        if out_ext == ".wav":
            sf.write(out_audio_path, Y, sr)
        else:
            self._encode_audio(Y, sr, in_audio_path, out_audio_path, out_ext)

        self.progressed.emit(90)

    def _encode_audio(
        self, Y: np.ndarray, sr: int, in_path: str, out_path: str, out_ext: str
    ) -> None:
        """Encode with ffmpeg, taking tags and cover art from the input file."""
        fd, tmp_path = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        try:
            sf.write(tmp_path, Y, sr)
            args = ["-y", "-i", tmp_path, "-i", in_path, "-map", "0:a", "-map_metadata", "1"]
            if out_ext in _COVER_ART_EXTS:
                args += ["-map", "1:v?", "-c:v", "copy", "-disposition:v", "attached_pic"]
            run_ffmpeg([*args, *_AUDIO_ENCODERS[out_ext], out_path], "encode audio")
        finally:
            os.remove(tmp_path)

    def _process_video(self) -> None:
        self.progressed.emit(12)
        in_path = self.cfg.in_path
        out_path = self.cfg.out_path

        with tempfile.TemporaryDirectory() as td:
            temp_audio = os.path.join(td, "orig_audio.wav")
            temp_shifted = os.path.join(td, "shifted.wav")

            # 1) Extract audio to WAV (keep original rate & channels)
            run_ffmpeg(
                ["-y", "-i", in_path, "-vn", "-acodec", "pcm_s16le", temp_audio],
                "extract audio",
            )
            self.progressed.emit(40)

            # 2) Process audio with librosa
            self._process_audio(temp_audio, temp_shifted)
            self.progressed.emit(70)

            # 3) Mux the shifted audio back with the original streams
            in_ext = os.path.splitext(in_path)[1].lower()
            out_ext = os.path.splitext(out_path)[1].lower()
            maps = ["-map", "0:v:0", "-map", "1:a:0"]
            if out_ext == in_ext:
                # Same container, so everything besides the audio fits as it is
                maps = ["-map", "0:v", "-map", "1:a:0", "-map", "0:s?"]
                if out_ext == ".mkv":
                    maps += ["-map", "0:t?"]  # fonts used by styled subtitles
            run_ffmpeg(
                ["-y", "-i", in_path, "-i", temp_shifted, *maps,
                 "-c", "copy", "-c:a", "aac", "-b:a", "256k", out_path],
                "mux",
            )
            self.progressed.emit(95)


def resource_path(*parts: str) -> str:
    """Path to a bundled resource, working both frozen and from source."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        base = sys._MEIPASS
    else:
        base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, *parts)


def _asset_url(name: str) -> str:
    """Forward-slash path for use inside the Qt stylesheet."""
    return resource_path("assets", name).replace("\\", "/")


_ARROW_DOWN = _asset_url("arrow-down.svg")
_ARROW_UP = _asset_url("arrow-up.svg")


# ---------------------------------------------------------------------------
# Theme
#
# The look is locked to this dark palette no matter what theme the OS uses:
#  - Fusion style (ignores platform theme engines)
#  - a complete QPalette, including Disabled roles
#  - an application-wide stylesheet (also covers QMessageBox and popups)
#  - the Qt color scheme is forced to Dark where supported (title bar)
# ---------------------------------------------------------------------------

C_BG = "#110d0f"          # window background
C_CARD = "#1a1417"        # card / input background
C_CARD_2 = "#231b1f"      # raised surfaces
C_BORDER = "#3d2f35"      # subtle borders
C_TEXT = "#f8f1f3"        # main text
C_SUB = "#bdaab0"         # secondary text
C_MUTED = "#97838a"       # muted text
C_DISABLED = "#77666c"
C_INK = "#0a0a10"         # text on the accent, same as the icon's wave
# The icon's gradient, and its midpoint for places that need one flat color
C_PINK = "#ff4fb0"
C_ORANGE = "#ff9a5c"
C_ACCENT = "#ff7586"

STYLESHEET = f"""
QWidget {{
    background-color: {C_BG};
    color: {C_TEXT};
    font-family: "Segoe UI", "Inter", "Roboto", sans-serif;
    font-size: 14px;
}}
#title {{
    font-size: 30px;
    font-weight: 800;
    letter-spacing: 1px;
    color: {C_TEXT};
    background: transparent;
}}
#titleAccent {{
    font-size: 30px;
    font-weight: 800;
    letter-spacing: 1px;
    color: {C_ACCENT};
    background: transparent;
}}
#subtitle {{
    font-size: 13px;
    color: {C_SUB};
    background: transparent;
}}

/* --- drop zone ------------------------------------------------------- */
#dropZone {{
    border: 2px dashed {C_BORDER};
    border-radius: 16px;
    background-color: {C_CARD};
}}
#dropZone:hover {{
    border-color: {C_ACCENT};
    background-color: {C_CARD_2};
}}
#dropZone[dragOver="true"] {{
    border: 2px dashed {C_ACCENT};
    background-color: rgba(255, 117, 134, 0.10);
}}
#dropZone[loaded="true"] {{
    border: 2px solid {C_BORDER};
}}
#dropIcon {{
    background: transparent;
}}
#dropTitle {{
    font-size: 15px;
    font-weight: 600;
    color: {C_TEXT};
    background: transparent;
}}
#dropHint {{
    font-size: 12px;
    color: {C_MUTED};
    background: transparent;
}}

/* --- control card ----------------------------------------------------- */
QFrame[class="card"] {{
    border: 1px solid {C_BORDER};
    border-radius: 16px;
    background-color: {C_CARD};
}}
#sectionLabel {{
    font-weight: 600;
    font-size: 13px;
    color: {C_SUB};
    background: transparent;
}}
#unitSuffix {{
    color: {C_MUTED};
    font-size: 13px;
    background: transparent;
}}
#statusLabel {{
    font-size: 12px;
    color: {C_SUB};
    background: transparent;
}}
#divider {{
    background-color: {C_BORDER};
    max-height: 1px;
    border: none;
}}

/* --- buttons ----------------------------------------------------------- */
QPushButton {{
    background-color: {C_CARD_2};
    border: 1px solid {C_BORDER};
    border-radius: 10px;
    padding: 9px 20px;
    font-weight: 600;
    color: {C_TEXT};
}}
QPushButton:hover {{
    border-color: {C_ACCENT};
    background-color: #2d2328;
}}
QPushButton:pressed {{
    background-color: {C_CARD};
}}
QPushButton:disabled {{
    color: {C_DISABLED};
    border-color: {C_BORDER};
    background-color: {C_CARD};
}}
QPushButton#primaryButton {{
    background: qlineargradient(
        x1:0, y1:0, x2:1, y2:1,
        stop:0 {C_PINK}, stop:1 {C_ORANGE}
    );
    border: none;
    color: {C_INK};
    font-weight: 700;
    padding: 10px 26px;
}}
QPushButton#primaryButton:hover {{
    background: qlineargradient(
        x1:0, y1:0, x2:1, y2:1,
        stop:0 #ff6dbd, stop:1 #ffab76
    );
}}
QPushButton#primaryButton:pressed {{
    background: qlineargradient(
        x1:0, y1:0, x2:1, y2:1,
        stop:0 #e0439a, stop:1 #e0854c
    );
}}
QPushButton#primaryButton:disabled {{
    background: {C_CARD_2};
    color: {C_DISABLED};
    border: 1px solid {C_BORDER};
}}

/* --- inputs ------------------------------------------------------------ */
QComboBox, QDoubleSpinBox {{
    background-color: {C_CARD};
    border: 1px solid {C_BORDER};
    border-radius: 10px;
    padding: 6px 12px;
    min-height: 30px;
    selection-background-color: rgba(255, 117, 134, 0.35);
    selection-color: {C_TEXT};
}}
QComboBox:hover, QDoubleSpinBox:hover {{
    border-color: {C_ACCENT};
}}
QComboBox:disabled, QDoubleSpinBox:disabled {{
    color: {C_DISABLED};
}}
QComboBox::drop-down {{
    border: none;
    width: 26px;
}}
QComboBox::down-arrow {{
    image: url("{_ARROW_DOWN}");
    width: 12px;
    height: 12px;
    margin-right: 8px;
}}
QComboBox QAbstractItemView {{
    background-color: {C_CARD_2};
    border: 1px solid {C_BORDER};
    border-radius: 8px;
    padding: 4px;
    outline: none;
    selection-background-color: rgba(255, 117, 134, 0.25);
    selection-color: {C_TEXT};
}}
QDoubleSpinBox::up-button, QDoubleSpinBox::down-button {{
    background: transparent;
    border: none;
    width: 20px;
}}
QDoubleSpinBox::up-arrow {{
    image: url("{_ARROW_UP}");
    width: 10px;
    height: 10px;
}}
QDoubleSpinBox::down-arrow {{
    image: url("{_ARROW_DOWN}");
    width: 10px;
    height: 10px;
}}

/* --- checkbox ---------------------------------------------------------- */
QCheckBox {{
    background: transparent;
    spacing: 8px;
    color: {C_TEXT};
}}
QCheckBox:disabled {{
    color: {C_DISABLED};
}}
QCheckBox::indicator {{
    width: 16px;
    height: 16px;
    border: 1px solid {C_BORDER};
    border-radius: 5px;
    background-color: {C_CARD};
}}
QCheckBox::indicator:hover {{
    border-color: {C_ACCENT};
}}
QCheckBox::indicator:checked {{
    border: 1px solid {C_ACCENT};
    background: qlineargradient(
        x1:0, y1:0, x2:1, y2:1,
        stop:0 {C_PINK}, stop:1 {C_ORANGE}
    );
}}

/* --- slider ------------------------------------------------------------ */
QSlider {{
    background: transparent;
}}
QSlider::groove:horizontal {{
    height: 6px;
    background: {C_BORDER};
    border-radius: 3px;
    margin: 0 2px;
}}
QSlider::handle:horizontal {{
    width: 20px;
    height: 20px;
    margin: -9px 0;
    background: {C_TEXT};
    border: 2px solid {C_BG};
    border-radius: 10px;
}}
QSlider::handle:horizontal:hover {{
    background: #ffffff;
}}
QSlider::sub-page:horizontal {{
    background: qlineargradient(
        x1:0, y1:0, x2:1, y2:0,
        stop:0 {C_PINK}, stop:1 {C_ORANGE}
    );
    border-radius: 3px;
}}
QSlider::sub-page:horizontal:disabled {{
    background: {C_BORDER};
}}
QSlider::handle:horizontal:disabled {{
    background: {C_DISABLED};
}}

/* --- progress ----------------------------------------------------------- */
QProgressBar {{
    background-color: {C_BORDER};
    border: none;
    border-radius: 3px;
}}
QProgressBar::chunk {{
    border-radius: 3px;
    background: qlineargradient(
        x1:0, y1:0, x2:1, y2:0,
        stop:0 {C_PINK}, stop:1 {C_ORANGE}
    );
}}

/* --- dialogs / misc ------------------------------------------------------ */
QMessageBox {{
    background-color: {C_CARD_2};
}}
QMessageBox QLabel {{
    background: transparent;
    color: {C_TEXT};
}}
QToolTip {{
    background-color: {C_CARD_2};
    color: {C_TEXT};
    border: 1px solid {C_ACCENT};
    padding: 4px 8px;
}}
QScrollBar:vertical {{
    background: {C_CARD};
    width: 10px;
    border-radius: 5px;
}}
QScrollBar::handle:vertical {{
    background: {C_BORDER};
    border-radius: 5px;
    min-height: 24px;
}}
QScrollBar::handle:vertical:hover {{
    background: {C_MUTED};
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
    height: 0;
}}
"""


def make_dark_palette() -> QPalette:
    """Complete fixed palette so no widget falls back to the OS theme."""
    p = QPalette()
    roles = {
        QPalette.ColorRole.Window: C_BG,
        QPalette.ColorRole.WindowText: C_TEXT,
        QPalette.ColorRole.Base: C_CARD,
        QPalette.ColorRole.AlternateBase: C_CARD_2,
        QPalette.ColorRole.Text: C_TEXT,
        QPalette.ColorRole.Button: C_CARD_2,
        QPalette.ColorRole.ButtonText: C_TEXT,
        QPalette.ColorRole.BrightText: "#ffffff",
        QPalette.ColorRole.Highlight: C_ACCENT,
        QPalette.ColorRole.HighlightedText: C_INK,
        QPalette.ColorRole.ToolTipBase: C_CARD_2,
        QPalette.ColorRole.ToolTipText: C_TEXT,
        QPalette.ColorRole.Link: C_ACCENT,
        QPalette.ColorRole.LinkVisited: C_ORANGE,
        QPalette.ColorRole.PlaceholderText: C_MUTED,
    }
    for role, color in roles.items():
        p.setColor(role, QColor(color))
    # Disabled group — keep it consistent instead of inheriting OS greys
    for role in (QPalette.ColorRole.WindowText, QPalette.ColorRole.Text,
                 QPalette.ColorRole.ButtonText):
        p.setColor(QPalette.ColorGroup.Disabled, role, QColor(C_DISABLED))
    p.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Base, QColor(C_CARD))
    p.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Button, QColor(C_CARD))
    return p


def force_dark_title_bar(widget: QWidget) -> None:
    """Keep the Windows title bar dark even when the OS uses a light theme."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        hwnd = int(widget.winId())
        value = ctypes.c_int(1)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (19 on older builds)
            res = ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, attr, ctypes.byref(value), ctypes.sizeof(value)
            )
            if res == 0:
                break
    except Exception:
        pass


class DropZone(QFrame):
    """Clickable drop target that highlights while a file is dragged over."""

    clicked = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("dropZone")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumHeight(110)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 18, 16, 18)
        layout.setSpacing(4)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.icon_label = QLabel()
        self.icon_label.setPixmap(QIcon(resource_path("assets", "wave.svg")).pixmap(36, 36))
        self.icon_label.setObjectName("dropIcon")
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.title_label = QLabel("Drop your audio or video file here")
        self.title_label.setObjectName("dropTitle")
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.hint_label = QLabel("or click to browse · wav mp3 ogg flac m4a aac · mp4 mov mkv")
        self.hint_label.setObjectName("dropHint")
        self.hint_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        layout.addWidget(self.icon_label)
        layout.addWidget(self.title_label)
        layout.addWidget(self.hint_label)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # type: ignore[override]
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)

    def set_drag_over(self, on: bool) -> None:
        self.setProperty("dragOver", "true" if on else "false")
        self.style().unpolish(self)
        self.style().polish(self)

    def set_loaded(self, filename: Optional[str]) -> None:
        if filename:
            self.title_label.setText(filename)
            self.hint_label.setText("Click to choose a different file")
            self.setProperty("loaded", "true")
        else:
            self.title_label.setText("Drop your audio or video file here")
            self.hint_label.setText(
                "or click to browse · wav mp3 ogg flac m4a aac · mp4 mov mkv"
            )
            self.setProperty("loaded", "false")
        self.style().unpolish(self)
        self.style().polish(self)


class PitchShifterApp(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.setAcceptDrops(True)
        self.setWindowTitle("PitchShifter")
        self.setMinimumSize(720, 600)
        self.resize(880, 670)

        self.in_path: Optional[str] = None
        self.worker: Optional[ProcessorThread] = None
        self._unit_index = 0

        root = QVBoxLayout(self)
        root.setContentsMargins(28, 24, 28, 24)
        root.setSpacing(18)

        # --- header ---
        topbar = QHBoxLayout()

        titlebox = QVBoxLayout()
        titlebox.setSpacing(2)

        title_row = QHBoxLayout()
        title_row.setSpacing(0)
        title_a = QLabel("Pitch")
        title_a.setObjectName("titleAccent")
        title_b = QLabel("Shifter")
        title_b.setObjectName("title")
        title_row.addWidget(title_a)
        title_row.addWidget(title_b)
        title_row.addStretch(1)

        subtitle = QLabel("Drop audio/video · shift pitch · export")
        subtitle.setObjectName("subtitle")

        titlebox.addLayout(title_row)
        titlebox.addWidget(subtitle)
        topbar.addLayout(titlebox, 1)

        # --- drop zone ---
        self.drop_zone = DropZone()
        self.drop_zone.clicked.connect(self.choose_file)

        # --- control card ---
        card = QFrame()
        card.setProperty("class", "card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(22, 22, 22, 22)
        card_layout.setSpacing(16)

        grid = QGridLayout()
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(14)
        grid.setColumnStretch(1, 1)

        # Row 0: shift amount
        shift_caption = QLabel("Shift amount")
        shift_caption.setObjectName("sectionLabel")

        self.shift_slider = QSlider(Qt.Orientation.Horizontal)
        self.shift_slider.setRange(-MAX_SHIFT_SEMITONES, MAX_SHIFT_SEMITONES)
        self.shift_slider.setSingleStep(1)
        self.shift_slider.setValue(0)
        self.shift_slider.setFixedHeight(24)

        self.shift_spin = QDoubleSpinBox()
        self.shift_spin.setRange(-float(MAX_SHIFT_SEMITONES), float(MAX_SHIFT_SEMITONES))
        self.shift_spin.setDecimals(2)
        self.shift_spin.setSingleStep(0.1)
        self.shift_spin.setFixedWidth(96)

        self.unit_label = QLabel("semitones")
        self.unit_label.setObjectName("unitSuffix")

        self.shift_slider.valueChanged.connect(self._slider_moved)
        self.shift_spin.valueChanged.connect(self._spin_changed)

        shift_box = QHBoxLayout()
        shift_box.setSpacing(12)
        shift_box.addWidget(self.shift_slider, 1)
        shift_box.addWidget(self.shift_spin)
        shift_box.addWidget(self.unit_label)

        grid.addWidget(shift_caption, 0, 0)
        grid.addLayout(shift_box, 0, 1)

        # Row 1: units
        unit_caption = QLabel("Pitch units")
        unit_caption.setObjectName("sectionLabel")

        self.unit_combo = QComboBox()
        self.unit_combo.addItems(["Semitones", "Tones (1 tone = 2 semitones)"])
        self.unit_combo.setMinimumWidth(220)

        unit_box = QHBoxLayout()
        unit_box.addWidget(self.unit_combo)
        unit_box.addStretch(1)

        grid.addWidget(unit_caption, 1, 0)
        grid.addLayout(unit_box, 1, 1)

        # Row 2: resample
        sr_caption = QLabel("Resample")
        sr_caption.setObjectName("sectionLabel")

        self.sr_combo = QComboBox()
        self.sr_combo.addItems(["Keep original", "44100 Hz", "48000 Hz", "96000 Hz"])
        self.sr_combo.setMinimumWidth(220)

        sr_box = QHBoxLayout()
        sr_box.addWidget(self.sr_combo)
        sr_box.addStretch(1)

        grid.addWidget(sr_caption, 2, 0)
        grid.addLayout(sr_box, 2, 1)

        # Row 3: volume
        vol_caption = QLabel("Volume")
        vol_caption.setObjectName("sectionLabel")

        self.gain_slider = QSlider(Qt.Orientation.Horizontal)
        self.gain_slider.setRange(MIN_GAIN_DB, MAX_GAIN_DB)
        self.gain_slider.setSingleStep(1)
        self.gain_slider.setValue(0)
        self.gain_slider.setFixedHeight(24)

        self.gain_spin = QDoubleSpinBox()
        self.gain_spin.setRange(float(MIN_GAIN_DB), float(MAX_GAIN_DB))
        self.gain_spin.setDecimals(1)
        self.gain_spin.setSingleStep(0.5)
        self.gain_spin.setFixedWidth(96)

        gain_unit = QLabel("dB")
        gain_unit.setObjectName("unitSuffix")

        self.gain_slider.valueChanged.connect(self._gain_slider_moved)
        self.gain_spin.valueChanged.connect(self._gain_spin_changed)

        self.normalize_check = QCheckBox("Auto-normalize")
        self.normalize_check.setToolTip(
            f"Bring the file to a standard loudness ({TARGET_LOUDNESS_LUFS:g} LUFS).\n"
            "Quiet tracks get louder, loud ones get softer.\n"
            "Peaks are limited, so the result never clips."
        )
        self.normalize_check.toggled.connect(self._normalize_toggled)

        gain_box = QHBoxLayout()
        gain_box.setSpacing(12)
        gain_box.addWidget(self.gain_slider, 1)
        gain_box.addWidget(self.gain_spin)
        gain_box.addWidget(gain_unit)
        gain_box.addSpacing(6)
        gain_box.addWidget(self.normalize_check)

        grid.addWidget(vol_caption, 3, 0)
        grid.addLayout(gain_box, 3, 1)

        card_layout.addLayout(grid)

        divider = QFrame()
        divider.setObjectName("divider")
        divider.setFrameShape(QFrame.Shape.HLine)
        divider.setFixedHeight(1)
        card_layout.addWidget(divider)

        # Progress + status
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setFixedHeight(6)
        self.progress.setTextVisible(False)

        self.status_label = QLabel("Ready. Drop a file or click the box above.")
        self.status_label.setObjectName("statusLabel")

        # Buttons row
        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)

        self.btn_reset = QPushButton("Reset")
        self.btn_reset.clicked.connect(self.reset_controls)

        self.btn_export = QPushButton("Export…")
        self.btn_export.setObjectName("primaryButton")
        self.btn_export.setEnabled(False)
        self.btn_export.clicked.connect(self.export_file)

        btn_row.addWidget(self.status_label, 1)
        btn_row.addWidget(self.btn_reset)
        btn_row.addWidget(self.btn_export)

        card_layout.addWidget(self.progress)
        card_layout.addLayout(btn_row)

        # --- assemble ---
        root.addLayout(topbar)
        root.addWidget(self.drop_zone)
        root.addWidget(card)
        root.addStretch(1)

        self.init_font()
        self.unit_combo.currentIndexChanged.connect(self._unit_changed)

    # --- UI behavior ---
    def init_font(self) -> None:
        """Set a slightly larger base font for readability."""
        f = self.font()
        f.setPointSizeF(10.5)
        app = QApplication.instance()
        if app is not None:
            app.setFont(f)

    # --- slider/spin sync (block signals so fractional values survive) ---
    def _slider_moved(self, v: int) -> None:
        self.shift_spin.blockSignals(True)
        self.shift_spin.setValue(float(v))
        self.shift_spin.blockSignals(False)

    def _spin_changed(self, v: float) -> None:
        self.shift_slider.blockSignals(True)
        self.shift_slider.setValue(int(round(v)))
        self.shift_slider.blockSignals(False)

    def _unit_changed(self, index: int) -> None:
        """Convert the current value and keep ±MAX_SHIFT_SEMITONES effective."""
        value = self.shift_spin.value()
        if index == self._unit_index:
            return
        if index == 0:
            limit = MAX_SHIFT_SEMITONES
            value *= 2.0  # tones -> semitones
            self.unit_label.setText("semitones")
        else:
            limit = MAX_SHIFT_SEMITONES // 2
            value /= 2.0  # semitones -> tones
            self.unit_label.setText("tones")
        self._unit_index = index

        self.shift_slider.blockSignals(True)
        self.shift_spin.blockSignals(True)
        self.shift_slider.setRange(-limit, limit)
        self.shift_spin.setRange(-float(limit), float(limit))
        self.shift_spin.setValue(value)
        self.shift_slider.setValue(int(round(value)))
        self.shift_spin.blockSignals(False)
        self.shift_slider.blockSignals(False)

    def _gain_slider_moved(self, v: int) -> None:
        self.gain_spin.blockSignals(True)
        self.gain_spin.setValue(float(v))
        self.gain_spin.blockSignals(False)

    def _gain_spin_changed(self, v: float) -> None:
        self.gain_slider.blockSignals(True)
        self.gain_slider.setValue(int(round(v)))
        self.gain_slider.blockSignals(False)

    def _normalize_toggled(self, on: bool) -> None:
        # Auto-normalize picks the gain itself, so the manual control doesn't apply
        self.gain_slider.setEnabled(not on)
        self.gain_spin.setEnabled(not on)

    def reset_controls(self) -> None:
        self.shift_spin.setValue(0.0)
        self.gain_spin.setValue(0.0)
        self.normalize_check.setChecked(False)

    # --- drag & drop ---
    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # type: ignore[override]
        urls = event.mimeData().urls()
        if urls:
            ext = os.path.splitext(urls[0].toLocalFile())[1].lower()
            if ext in (SUPPORTED_AUDIO_EXTS | SUPPORTED_VIDEO_EXTS):
                self.drop_zone.set_drag_over(True)
                event.acceptProposedAction()
                return
        super().dragEnterEvent(event)

    def dragLeaveEvent(self, event) -> None:  # type: ignore[override]
        self.drop_zone.set_drag_over(False)
        super().dragLeaveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:  # type: ignore[override]
        self.drop_zone.set_drag_over(False)
        urls = event.mimeData().urls()
        if urls:
            path = urls[0].toLocalFile()
            self.set_input_file(path)

    # --- actions ---
    def choose_file(self) -> None:
        filt = (
            "Media Files (*.wav *.mp3 *.ogg *.flac *.m4a *.aac *.mp4 *.mov *.mkv)"
        )
        start_dir = os.path.dirname(self.in_path) if self.in_path else os.path.expanduser("~")
        path, _ = QFileDialog.getOpenFileName(
            self, "Choose media file", start_dir, filt
        )
        if path:
            self.set_input_file(path)

    def set_input_file(self, path: str) -> None:
        ext = os.path.splitext(path)[1].lower()
        if ext not in (SUPPORTED_AUDIO_EXTS | SUPPORTED_VIDEO_EXTS):
            QMessageBox.warning(
                self, "Unsupported file", f"File type not supported: {ext}"
            )
            return
        self.in_path = path
        self.drop_zone.set_loaded(os.path.basename(path))
        self.status_label.setText(f"File loaded. It will be exported as {ext[1:].upper()}.")
        self.progress.setValue(0)
        self.btn_export.setEnabled(True)

    def export_file(self) -> None:
        if not self.in_path:
            return

        default_suffix, filt = export_format(self.in_path)
        out_path, _ = QFileDialog.getSaveFileName(
            self,
            "Export processed file",
            self.suggest_out_name(default_suffix),
            filt,
        )
        if not out_path:
            return

        allowed = SUPPORTED_VIDEO_EXTS if default_suffix in SUPPORTED_VIDEO_EXTS else SUPPORTED_AUDIO_EXTS
        if os.path.splitext(out_path)[1].lower() not in allowed:
            out_path += default_suffix
        if os.path.exists(out_path) and os.path.samefile(out_path, self.in_path):
            QMessageBox.warning(
                self, "Same file", "Choose a different name, so the original isn't overwritten."
            )
            return

        semis = float(self.shift_spin.value())
        if self.unit_combo.currentIndex() == 1:
            # Tones → semitones
            semis *= 2.0

        sr_text = self.sr_combo.currentText()
        sr = None if sr_text == "Keep original" else int(sr_text.split()[0])

        cfg = JobConfig(
            in_path=self.in_path,
            out_path=out_path,
            semitone_shift=semis,
            sr=sr,
            gain_db=float(self.gain_spin.value()),
            normalize=self.normalize_check.isChecked(),
        )
        self.run_job(cfg)

    def suggest_out_name(self, default_suffix: str) -> str:
        assert self.in_path
        stem, _ = os.path.splitext(self.in_path)
        shift = self.shift_spin.value()
        gain = self.gain_spin.value()
        normalize = self.normalize_check.isChecked()

        name = stem
        if shift != 0 or (gain == 0 and not normalize):
            sign = "+" if shift >= 0 else "-"
            unit = "semi" if self.unit_combo.currentIndex() == 0 else "tone"
            name += f"_pitch{sign}{abs(shift):g}{unit}"
        if normalize:
            name += "_normalized"
        elif gain != 0:
            name += f"_vol{gain:+g}dB"
        return name + default_suffix

    def run_job(self, cfg: JobConfig) -> None:
        if self.worker and self.worker.isRunning():
            QMessageBox.information(
                self, "Busy", "Please wait for the current job to finish."
            )
            return
        self.progress.setValue(0)
        self.status_label.setText("Processing… please wait.")
        self._set_busy(True)
        self.worker = ProcessorThread(cfg)
        self.worker.progressed.connect(self.on_progress)
        self.worker.finished_ok.connect(self.on_done)
        self.worker.failed.connect(self.on_fail)
        self.worker.start()

    def _set_busy(self, busy: bool) -> None:
        self.btn_export.setEnabled(not busy and self.in_path is not None)
        self.btn_reset.setEnabled(not busy)
        self.drop_zone.setEnabled(not busy)

    def closeEvent(self, event) -> None:  # type: ignore[override]
        if self.worker and self.worker.isRunning():
            QMessageBox.information(
                self, "Busy", "Please wait for the current job to finish before closing."
            )
            event.ignore()
            return
        super().closeEvent(event)

    @Slot(int)
    def on_progress(self, v: int) -> None:
        self.progress.setValue(v)
        self.status_label.setText(f"Processing… {v}%")

    @Slot(str)
    def on_done(self, out_path: str) -> None:
        self.progress.setValue(100)
        self._set_busy(False)
        base = os.path.basename(out_path)
        gain = self.worker.applied_gain_db if self.worker else None
        vol_note = f" Volume {gain:+.1f} dB." if gain is not None else ""
        self.status_label.setText(f"Done. Exported to: {base}.{vol_note}")
        QMessageBox.information(self, "Done", f"Exported to:\n{out_path}\n{vol_note.strip()}")

    @Slot(str)
    def on_fail(self, msg: str) -> None:
        self.progress.setValue(0)
        self._set_busy(False)
        self.status_label.setText("Failed. Check the error message.")
        QMessageBox.critical(self, "Failed", msg)


def main() -> None:
    app = QApplication(sys.argv)

    # Lock the look: Fusion style ignores the platform theme engine, and the
    # fixed palette + app-wide stylesheet keep every widget (including
    # dialogs and popups) on our dark theme regardless of the OS theme.
    app.setStyle("Fusion")
    app.setPalette(make_dark_palette())
    app.setStyleSheet(STYLESHEET)

    # Qt 6.8+: force the dark color scheme (also darkens window frames)
    hints = app.styleHints()
    if hasattr(hints, "setColorScheme") and hasattr(Qt, "ColorScheme"):
        try:
            hints.setColorScheme(Qt.ColorScheme.Dark)
        except Exception:
            pass

    icon_path = resource_path("icons", "icon.png")
    if os.path.exists(icon_path):
        app.setWindowIcon(QIcon(icon_path))

    w = PitchShifterApp()
    w.show()
    force_dark_title_bar(w)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
