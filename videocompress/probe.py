# Author: Chanaveer Kadapatti
"""ffprobe wrapper plus frame sampling for the optional classification stage."""
from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import List


@dataclass
class VideoMetadata:
    path: Path
    width: int
    height: int
    duration_sec: float
    bitrate_bps: int
    codec: str
    fps: float
    size_bytes: int

    @property
    def megapixels(self) -> float:
        return (self.width * self.height) / 1_000_000


class ProbeError(RuntimeError):
    pass


def probe(path: Path) -> VideoMetadata:
    """Return container + first-video-stream metadata via ffprobe."""
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "v:0",
        "-show_entries",
        "stream=width,height,bit_rate,codec_name,r_frame_rate:format=duration,bit_rate,size",
        "-of", "json",
        str(path),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=30)
    except subprocess.CalledProcessError as e:
        raise ProbeError(f"ffprobe failed for {path}: {e.stderr.strip()}") from e
    except subprocess.TimeoutExpired as e:
        raise ProbeError(f"ffprobe timed out for {path}") from e

    data = json.loads(result.stdout or "{}")
    streams = data.get("streams") or []
    if not streams:
        raise ProbeError(f"No video stream found in {path}")
    stream = streams[0]
    fmt = data.get("format", {})

    width = int(stream.get("width") or 0)
    height = int(stream.get("height") or 0)
    if not width or not height:
        raise ProbeError(f"Could not determine resolution for {path}")

    # Stream bitrate is missing on some containers (e.g. mkv). Fall back to format bitrate.
    bitrate = int(stream.get("bit_rate") or fmt.get("bit_rate") or 0)
    duration = float(fmt.get("duration") or 0.0)
    codec = stream.get("codec_name") or "unknown"

    fps_str = stream.get("r_frame_rate", "0/1")
    try:
        num, den = fps_str.split("/")
        fps = float(num) / float(den) if float(den) else 0.0
    except (ValueError, ZeroDivisionError):
        fps = 0.0

    size_bytes = int(fmt.get("size") or 0)
    if not size_bytes:
        try:
            size_bytes = path.stat().st_size
        except OSError:
            size_bytes = 0

    return VideoMetadata(
        path=path,
        width=width,
        height=height,
        duration_sec=duration,
        bitrate_bps=bitrate,
        codec=codec,
        fps=fps,
        size_bytes=size_bytes,
    )


def extract_sample_frames(path: Path, num_frames: int, out_dir: Path) -> List[Path]:
    """Extract up to num_frames evenly spaced JPEGs into out_dir.

    Frames are downscaled to ≤640px wide to keep VLM payloads small.
    Returns the sorted list of frame paths actually produced (may be fewer than
    num_frames for very short clips).
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    meta = probe(path)
    if meta.duration_sec <= 0:
        raise ProbeError(f"Invalid duration for sampling: {path}")

    fps_frac = max(num_frames / meta.duration_sec, 0.01)
    pattern = str(out_dir / "frame_%03d.jpg")
    cmd = [
        "ffmpeg", "-v", "error", "-y", "-nostats",
        "-i", str(path),
        "-vf", f"fps={fps_frac:.6f},scale='min(640,iw)':-2",
        "-frames:v", str(num_frames),
        "-q:v", "3",
        pattern,
    ]
    try:
        subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=180)
    except subprocess.CalledProcessError as e:
        raise ProbeError(f"Frame extraction failed for {path}: {e.stderr.strip()}") from e
    except subprocess.TimeoutExpired as e:
        raise ProbeError(f"Frame extraction timed out for {path}") from e

    frames = sorted(out_dir.glob("frame_*.jpg"))
    if not frames:
        raise ProbeError(f"No frames extracted from {path}")
    return frames
