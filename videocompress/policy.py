# Author: Chanaveer Kadapatti
"""Policy resolver: classification → encode parameters.

Encoding rules live in policy.json as data, not code, so a non-engineer can
tune a CRF for a content type and re-run without a code change. This file
loads that JSON and resolves a {content_type, motion, detail} tuple into a
concrete EncodeParams object.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


@dataclass
class EncodeParams:
    crf: int
    audio_bitrate: str
    preset: str
    vmaf_floor: float
    max_retries: int
    crf_step_on_retry: int
    profile_name: str


class Policy:
    def __init__(self, data: dict):
        self.data = data
        self.defaults = data.get("defaults", {}) or {}
        self.profiles = data.get("profiles", {}) or {}
        self.motion_modifiers = data.get("motion_modifiers", {}) or {}
        self.detail_modifiers = data.get("detail_modifiers", {}) or {}
        self.triage_floor_kbps_per_mp = data.get("triage_floor_kbps_per_megapixel", 0) or 0

    def resolve(
        self,
        content_type: str,
        motion: str,
        detail: str,
        vmaf_floor_override: Optional[float] = None,
    ) -> EncodeParams:
        profile = self.profiles.get(content_type) or self.profiles.get("unknown") or {}
        crf = int(profile.get("crf", self.defaults.get("crf", 23)))
        crf += int(self.motion_modifiers.get(motion, 0))
        crf += int(self.detail_modifiers.get(detail, 0))
        crf = max(15, min(35, crf))   # clamp to a sane libx264/libx265 range

        audio_bitrate = str(
            profile.get("audio_bitrate", self.defaults.get("audio_bitrate", "128k"))
        )
        preset = str(profile.get("preset", self.defaults.get("preset", "medium")))
        vmaf_floor = float(
            vmaf_floor_override
            if vmaf_floor_override is not None
            else profile.get("vmaf_floor", self.defaults.get("vmaf_floor", 92))
        )
        max_retries = int(self.defaults.get("max_retries", 2))
        crf_step_on_retry = int(self.defaults.get("crf_step_on_retry", -2))
        profile_name = content_type if content_type in self.profiles else "unknown"

        return EncodeParams(
            crf=crf,
            audio_bitrate=audio_bitrate,
            preset=preset,
            vmaf_floor=vmaf_floor,
            max_retries=max_retries,
            crf_step_on_retry=crf_step_on_retry,
            profile_name=profile_name,
        )

    def should_triage_skip(self, bitrate_bps: int, megapixels: float) -> bool:
        """Return True when the source is already encoded efficiently enough to skip."""
        if not self.triage_floor_kbps_per_mp or megapixels <= 0 or bitrate_bps <= 0:
            return False
        floor_kbps = float(self.triage_floor_kbps_per_mp) * megapixels
        return (bitrate_bps / 1000.0) < floor_kbps


def load_policy(path: Path) -> Policy:
    with open(path, "r", encoding="utf-8") as f:
        return Policy(json.load(f) or {})
