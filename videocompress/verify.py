# Author: Chanaveer Kadapatti
"""VMAF quality scoring via ffmpeg's libvmaf filter.

VMAF (Video Multimethod Assessment Fusion) is the perceptual quality metric
used to verify the encode meets the per-profile floor before commit.

This is the safety net: even if the classifier picks an over-aggressive CRF,
VMAF catches it and the pipeline retries at a tighter quality target.
"""
from __future__ import annotations

import json
import logging
import subprocess
import tempfile
from pathlib import Path

log = logging.getLogger(__name__)


class VmafError(RuntimeError):
    pass


def vmaf_score(reference: Path, distorted: Path) -> float:
    """Return mean VMAF score (0–100) of distorted vs reference. Higher is better."""
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tmp:
        log_path = Path(tmp.name)
    try:
        # libvmaf log_path needs special escaping inside a filtergraph: backslashes
        # become forward-slashes and ':' becomes '\:'.
        log_arg = str(log_path).replace("\\", "/").replace(":", "\\:")
        # scale2ref makes the distorted match the reference resolution if they differ.
        # Order matters for libvmaf: [distorted][reference].
        filter_complex = (
            "[1:v][0:v]scale2ref=flags=bicubic[dist][ref];"
            f"[dist][ref]libvmaf=log_path={log_arg}:log_fmt=json"
        )
        cmd = [
            "ffmpeg", "-v", "error", "-nostats",
            "-i", str(reference),     # 0:v = reference
            "-i", str(distorted),     # 1:v = distorted
            "-lavfi", filter_complex,
            "-f", "null", "-",
        ]
        try:
            subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=3600)
        except subprocess.CalledProcessError as e:
            tail = (e.stderr or "").strip()[-500:]
            raise VmafError(f"libvmaf failed: {tail}") from e
        except subprocess.TimeoutExpired as e:
            raise VmafError("libvmaf timed out (>1h)") from e

        with open(log_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        pooled = data.get("pooled_metrics", {}).get("vmaf", {})
        mean = pooled.get("mean")
        if mean is None:
            # Older libvmaf versions write 'aggregate' instead of pooled_metrics.
            frames = data.get("frames", [])
            if frames:
                vals = [f.get("metrics", {}).get("vmaf") for f in frames]
                vals = [v for v in vals if v is not None]
                if vals:
                    return float(sum(vals) / len(vals))
            raise VmafError("No VMAF mean in libvmaf output")
        return float(mean)
    finally:
        try:
            log_path.unlink()
        except OSError:
            pass
