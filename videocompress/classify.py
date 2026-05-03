# Author: Chanaveer Kadapatti
"""Optional Vision-Language Model classification of video content.

Sends sampled frames to a local Ollama instance, asks for structured JSON, and
parses the response. Any failure (endpoint down, model missing, malformed JSON,
network timeout) becomes a graceful fallback to an "unknown" classification —
the pipeline never crashes because the LLM did.
"""
from __future__ import annotations

import base64
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import List

import requests

log = logging.getLogger(__name__)

VALID_CONTENT_TYPES = {
    "screencast", "animation", "talking_head", "sports", "cinematic", "mixed", "unknown",
}
VALID_LEVELS = {"low", "medium", "high"}


@dataclass
class Classification:
    content_type: str
    motion: str
    detail: str
    grain: str
    rationale: str
    source: str   # 'vlm' | 'fallback' | 'none'


PROMPT = """You are analyzing sampled frames from a single video to choose a compression profile.
Look at all the frames as samples from the same video. Respond with ONLY a JSON object
(no prose, no markdown fences) with these exact fields:
{
  "content_type": one of ["screencast","animation","talking_head","sports","cinematic","mixed"],
  "motion": one of ["low","medium","high"],
  "detail": one of ["low","high"],
  "grain": one of ["low","high"],
  "rationale": "one short sentence explaining your choice"
}

Definitions:
- screencast: screen recordings, slides, code editors, mostly static UI
- animation: 2D/3D animation, flat colors, cel-shaded
- talking_head: single speaker, low motion, simple background
- sports: high motion, fast cuts, athletic action
- cinematic: film/cinematic content, controlled motion, may have grain
- mixed: varied content within the video
"""


def classify(
    frames: List[Path],
    model: str,
    endpoint: str = "http://localhost:11434",
    timeout_sec: int = 60,
) -> Classification:
    """Classify a video from sampled frames. Returns a 'fallback' classification on any error."""
    try:
        images_b64 = [base64.b64encode(p.read_bytes()).decode("ascii") for p in frames]
        payload = {
            "model": model,
            "prompt": PROMPT,
            "images": images_b64,
            "format": "json",
            "stream": False,
            "options": {"temperature": 0.1},
        }
        r = requests.post(
            f"{endpoint.rstrip('/')}/api/generate",
            json=payload,
            timeout=timeout_sec,
        )
        r.raise_for_status()
        data = r.json()
        raw = (data.get("response") or "").strip()
        if not raw:
            raise ValueError("Empty response from LLM")
        parsed = json.loads(raw)
        return _validate(parsed)
    except Exception as e:
        log.warning("VLM classification failed (%s); using fallback", e)
        return Classification(
            content_type="unknown",
            motion="medium",
            detail="low",
            grain="low",
            rationale=f"VLM unavailable: {e}",
            source="fallback",
        )


def _validate(parsed: dict) -> Classification:
    ct = str(parsed.get("content_type", "unknown")).lower().strip()
    if ct not in VALID_CONTENT_TYPES:
        ct = "unknown"
    motion = str(parsed.get("motion", "medium")).lower().strip()
    if motion not in VALID_LEVELS:
        motion = "medium"
    detail = str(parsed.get("detail", "low")).lower().strip()
    if detail not in {"low", "high"}:
        detail = "low"
    grain = str(parsed.get("grain", "low")).lower().strip()
    if grain not in {"low", "high"}:
        grain = "low"
    rationale = str(parsed.get("rationale", "")).strip()[:300]
    return Classification(
        content_type=ct,
        motion=motion,
        detail=detail,
        grain=grain,
        rationale=rationale or "(no rationale provided)",
        source="vlm",
    )


def health_check(endpoint: str, timeout_sec: int = 5) -> bool:
    """Quick liveness check against Ollama. Returns False on any error."""
    try:
        r = requests.get(f"{endpoint.rstrip('/')}/api/tags", timeout=timeout_sec)
        return r.ok
    except Exception:
        return False
