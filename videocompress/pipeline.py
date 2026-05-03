# Author: Chanaveer Kadapatti
"""Per-video orchestration.

Stages, in order:
  probe   → file metadata via ffprobe
  triage  → skip if source is already efficiently encoded (cheap heuristic)
  classify→ optional VLM (Qwen2.5-VL, MiniCPM-V, etc.) — fallback to 'unknown'
  policy  → resolve {content_type, motion, detail} → encode params (from policy.yaml)
  encode  → ffmpeg CRF encode
  verify  → VMAF score; retry with tighter CRF if below the per-profile floor
  commit  → in-place replace OR write a sibling -compressed.mp4

Every video produces a ManifestRow capturing the inputs, the decision, and
why. The manifest is the audit log.
"""
from __future__ import annotations

import dataclasses
import logging
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from . import classify as classify_mod
from . import encode as encode_mod
from . import probe as probe_mod
from . import verify as verify_mod
from .discover import WorkItem
from .manifest import ManifestRow, now_iso
from .policy import EncodeParams, Policy

log = logging.getLogger(__name__)


@dataclass
class PipelineConfig:
    use_llm: bool
    llm_endpoint: str
    llm_model: str
    llm_num_frames: int
    llm_timeout_sec: int
    in_place: bool
    output_dir: Optional[Path]
    codec: str
    threads: int
    vmaf_enabled: bool
    vmaf_floor_override: Optional[float]
    delete_smaller: bool


def process_video(item: WorkItem, policy: Policy, config: PipelineConfig) -> ManifestRow:
    """Run the pipeline for a single video. Never raises — all failures land in row.error."""
    row = ManifestRow(input_path=str(item.path), status="in_progress", started_at=now_iso())

    try:
        # ---- explicit user skip from CSV ----
        if item.action == "skip":
            row.status = "skipped"
            row.decision = "skipped-by-user"
            row.finished_at = now_iso()
            return row

        if not item.path.exists():
            return _fail(row, f"Input file not found: {item.path}")

        # ---- probe ----
        try:
            meta = probe_mod.probe(item.path)
        except probe_mod.ProbeError as e:
            return _fail(row, f"probe: {e}")

        row.width = str(meta.width)
        row.height = str(meta.height)
        row.original_bitrate_bps = str(meta.bitrate_bps)
        row.original_size_bytes = str(meta.size_bytes)

        # ---- triage ----
        if policy.should_triage_skip(meta.bitrate_bps, meta.megapixels):
            row.status = "skipped"
            row.decision = "skipped-already-efficient"
            row.finished_at = now_iso()
            log.info("Triage skip (already efficient): %s", item.path.name)
            return row

        # ---- classify ----
        if config.use_llm and item.crf_override is None:
            with tempfile.TemporaryDirectory(prefix="vc_frames_") as tmp:
                try:
                    frames = probe_mod.extract_sample_frames(
                        item.path, config.llm_num_frames, Path(tmp)
                    )
                    classification = classify_mod.classify(
                        frames,
                        model=config.llm_model,
                        endpoint=config.llm_endpoint,
                        timeout_sec=config.llm_timeout_sec,
                    )
                except probe_mod.ProbeError as e:
                    log.warning("Frame extraction failed for %s: %s", item.path.name, e)
                    classification = classify_mod.Classification(
                        "unknown", "medium", "low", "low",
                        f"frame extraction failed: {e}", "fallback",
                    )
        else:
            reason = "LLM disabled" if not config.use_llm else "CRF override provided"
            classification = classify_mod.Classification(
                "unknown", "medium", "low", "low", reason, "none",
            )

        row.content_type = classification.content_type
        row.motion = classification.motion
        row.detail = classification.detail
        row.classifier = classification.source
        row.rationale = classification.rationale

        # ---- policy resolution + CSV overrides ----
        params = policy.resolve(
            classification.content_type,
            classification.motion,
            classification.detail,
            vmaf_floor_override=config.vmaf_floor_override,
        )
        if item.crf_override is not None:
            params = dataclasses.replace(
                params,
                crf=int(item.crf_override),
                audio_bitrate=item.audio_bitrate_override or params.audio_bitrate,
                profile_name="csv-override",
            )
        elif item.audio_bitrate_override:
            params = dataclasses.replace(params, audio_bitrate=item.audio_bitrate_override)

        # ---- encode + verify (with retry) ----
        output_path = _output_path_for(item.path, config.output_dir)
        row.output_path = str(output_path)

        retries = 0
        cur_params = params
        last_vmaf: Optional[float] = None

        while True:
            try:
                encode_mod.encode(
                    item.path, output_path, cur_params,
                    codec=config.codec, threads=config.threads,
                )
            except encode_mod.EncodeError as e:
                return _fail(row, f"encode: {e}", output_path=output_path)

            if not config.vmaf_enabled:
                last_vmaf = None
                break

            try:
                last_vmaf = verify_mod.vmaf_score(item.path, output_path)
            except verify_mod.VmafError as e:
                log.warning("VMAF failed for %s: %s — accepting encode without verification",
                            item.path.name, e)
                last_vmaf = None
                break

            log.info("VMAF=%.2f (floor=%.2f) for %s",
                     last_vmaf, cur_params.vmaf_floor, item.path.name)
            if last_vmaf >= cur_params.vmaf_floor:
                break
            if retries >= cur_params.max_retries:
                break

            retries += 1
            new_crf = max(15, cur_params.crf + cur_params.crf_step_on_retry)
            if new_crf == cur_params.crf:
                break
            log.info("Retry %d: lowering CRF %d → %d", retries, cur_params.crf, new_crf)
            cur_params = dataclasses.replace(cur_params, crf=new_crf)

        row.crf = str(cur_params.crf)
        row.audio_bitrate = cur_params.audio_bitrate
        row.vmaf_score = f"{last_vmaf:.2f}" if last_vmaf is not None else ""
        row.retries = str(retries)

        # ---- commit decision ----
        compressed_size = output_path.stat().st_size if output_path.exists() else 0
        row.compressed_size_bytes = str(compressed_size)
        if meta.size_bytes > 0 and compressed_size > 0:
            savings = (1.0 - compressed_size / meta.size_bytes) * 100.0
            row.savings_pct = f"{savings:.1f}"

        quality_ok = (last_vmaf is None) or (last_vmaf >= cur_params.vmaf_floor)

        if not quality_ok:
            _safe_unlink(output_path)
            row.status = "failed"
            row.decision = "abandoned"
            row.error = (f"VMAF {last_vmaf:.2f} below floor {cur_params.vmaf_floor:.2f} "
                         f"after {retries} retries")
            row.finished_at = now_iso()
            return row

        if config.delete_smaller and compressed_size >= meta.size_bytes and meta.size_bytes > 0:
            _safe_unlink(output_path)
            row.status = "skipped"
            row.decision = "skipped-no-savings"
            row.finished_at = now_iso()
            return row

        if config.in_place:
            try:
                shutil.move(str(output_path), str(item.path))
                row.output_path = str(item.path)
                row.decision = "committed"
            except OSError as e:
                return _fail(row, f"in-place replace failed: {e}", output_path=output_path)
        else:
            row.decision = "sibling"

        row.status = "done"
        row.finished_at = now_iso()
        return row

    except Exception as e:
        # Belt-and-suspenders: never let the pipeline crash the run loop.
        log.exception("Unexpected error processing %s", item.path)
        return _fail(row, f"unexpected: {e}")


def _output_path_for(input_path: Path, output_dir: Optional[Path]) -> Path:
    stem = input_path.stem
    if output_dir:
        output_dir.mkdir(parents=True, exist_ok=True)
        return output_dir / f"{stem}-compressed.mp4"
    return input_path.with_name(f"{stem}-compressed.mp4")


def _safe_unlink(path: Path) -> None:
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


def _fail(row: ManifestRow, msg: str, output_path: Optional[Path] = None) -> ManifestRow:
    log.error("%s: %s", row.input_path, msg)
    if output_path is not None:
        _safe_unlink(output_path)
    row.status = "failed"
    row.error = msg
    row.finished_at = now_iso()
    return row
