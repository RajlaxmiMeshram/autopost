"""
Automatic video thumbnails for Earnon posts.

Mirrors Earnon's own post editor: take evenly spaced frames from the video, then
pick one. The pick is automatic: the frame with the most contrast and detail wins,
so black, blank and blurred frames are avoided. Needs only ffmpeg.
"""

import json
import math
import shutil
import subprocess

CANDIDATE_COUNT = 6
MAX_WIDTH = 1280
SAMPLE_W, SAMPLE_H = 96, 96
COMMAND_TIMEOUT = 60


class ThumbnailError(Exception):
    def __init__(self, message, retryable=True):
        super().__init__(message)
        self.retryable = retryable


def _run(command):
    try:
        proc = subprocess.run(
            command, stdin=subprocess.DEVNULL, capture_output=True,
            timeout=COMMAND_TIMEOUT, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return b""
    return proc.stdout if proc.returncode == 0 else b""


def _duration_seconds(source):
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return 0.0
    out = _run([ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "json", source])
    try:
        return max(0.0, float(json.loads(out)["format"]["duration"]))
    except (ValueError, KeyError, TypeError):
        return 0.0


def _frame(ffmpeg, source, position, output_args):
    return _run([
        ffmpeg, "-v", "error", "-ss", f"{position:.2f}", "-i", source,
        "-map", "0:v:0", "-frames:v", "1", *output_args, "pipe:1",
    ])


def _score(gray):
    """Higher is better: contrast plus edge detail, reduced for very dark/bright frames."""
    n = len(gray)
    mean = sum(gray) / n
    contrast = math.sqrt(sum((v - mean) ** 2 for v in gray) / n)
    detail = sum(
        abs(gray[i] - gray[i + 1]) for i in range(n - 1) if (i + 1) % SAMPLE_W
    ) / n
    score = contrast + 2 * detail
    return score * 0.3 if mean < 30 or mean > 230 else score


def create_thumbnail(source):
    """Return JPEG bytes of the best frame. `source` is a file path or a URL."""
    source = str(source)
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise ThumbnailError("Cannot create a thumbnail: ffmpeg is not installed or not on PATH.", retryable=False)

    duration = _duration_seconds(source)
    if duration:
        step = duration * 0.8 / (CANDIDATE_COUNT - 1)
        positions = [duration * 0.1 + step * i for i in range(CANDIDATE_COUNT)]
    else:
        positions = [1.0, 0.0]

    ranked = []
    for position in positions:
        gray = _frame(ffmpeg, source, position, [
            "-vf", f"scale={SAMPLE_W}:{SAMPLE_H}", "-pix_fmt", "gray", "-f", "rawvideo",
        ])
        if len(gray) == SAMPLE_W * SAMPLE_H:
            ranked.append((_score(gray), position))
    ranked.sort(reverse=True)

    for _, position in ranked or [(0, 0.0)]:
        jpeg = _frame(ffmpeg, source, position, [
            "-vf", f"scale='min({MAX_WIDTH},iw)':-2", "-q:v", "3", "-c:v", "mjpeg", "-f", "image2pipe",
        ])
        if jpeg.startswith(b"\xff\xd8"):
            return jpeg

    # The source is left out of the message: it can be a presigned URL.
    raise ThumbnailError("Could not create a thumbnail from this video.")
