# Author: Chanaveer Kadapatti
"""ffmpeg encode wrapper using CRF (Constant Rate Factor) for quality-targeted output."""
from __future__ import annotations

import logging
import subprocess
from pathlib import Path

from .policy import EncodeParams

log = logging.getLogger(__name__)


class EncodeError(RuntimeError):
    pass


def encode(
    input_path: Path,
    output_path: Path,
    params: EncodeParams,
    codec: str = "libx264",
    threads: int = 0,
) -> None:
    """Encode input → output with the given CRF/audio/preset.

    Raises EncodeError on any ffmpeg failure with the tail of stderr included.
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)

    cmd = [
        "ffmpeg", "-v", "error", "-y", "-nostats",
        "-i", str(input_path),
        "-c:v", codec,
        "-crf", str(params.crf),
        "-preset", params.preset,
        "-c:a", "aac",
        "-b:a", params.audio_bitrate,
        "-movflags", "+faststart",
        "-threads", str(threads),
        str(output_path),
    ]
    log.info(
        "Encoding %s → %s (codec=%s CRF=%d preset=%s audio=%s)",
        input_path.name, output_path.name, codec,
        params.crf, params.preset, params.audio_bitrate,
    )
    try:
        subprocess.run(cmd, capture_output=True, text=True, check=True)
    except subprocess.CalledProcessError as e:
        # Keep the tail of stderr; ffmpeg can be verbose.
        tail = (e.stderr or "").strip()[-500:]
        raise EncodeError(f"ffmpeg encode failed: {tail}") from e
