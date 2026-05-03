# Author: Chanaveer Kadapatti
"""CLI entrypoint and main run loop.

Designed for long, unattended runs:
- Per-video errors are caught and logged; the loop continues.
- SIGINT / SIGTERM trigger a graceful stop after the current video.
- The manifest is updated atomically after each video, so a kill -9 at the
  worst moment loses at most one in-progress encode.
"""
from __future__ import annotations

import argparse
import json
import logging
import shutil
import signal
import sys
from pathlib import Path
from typing import Optional

from . import __version__, classify
from .discover import read_plan_csv, walk_directory, write_plan_csv, WorkItem
from .manifest import Manifest, ManifestRow, now_iso
from .pipeline import PipelineConfig, process_video
from .policy import load_policy

log = logging.getLogger("videocompress")


DEFAULTS = {
    "output_dir": None,
    "manifest_path": "./manifest.csv",
    "llm": {
        "endpoint": "http://localhost:11434",
        "model": "qwen2.5vl:3b",
        "num_frames": 12,
        "timeout_sec": 60,
    },
    "encoder": {"codec": "libx264", "threads": 0},
    "vmaf": {"enabled": True, "floor_override": None},
    "behavior": {"in_place": False, "delete_smaller": True, "log_level": "INFO"},
}


_stop_requested = False


def _handle_signal(signum, frame):  # noqa: ARG001
    global _stop_requested
    _stop_requested = True
    log.warning("Stop requested (signal %d) — finishing current video then exiting...", signum)


def _merge(base, overlay):
    if not isinstance(base, dict) or not isinstance(overlay, dict):
        return overlay
    out = dict(base)
    for k, v in overlay.items():
        out[k] = _merge(out.get(k), v) if isinstance(v, dict) else v
    return out


def load_config(path: Optional[Path]) -> dict:
    if path and path.exists():
        with open(path, "r", encoding="utf-8") as f:
            user = json.load(f) or {}
        return _merge(DEFAULTS, user)
    return _merge(DEFAULTS, {})  # deep copy


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, str(level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=[logging.StreamHandler(sys.stderr)],
    )


def build_argparser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="videocompress",
        description="Content-aware video compression with optional VLM classification.",
    )
    src = p.add_mutually_exclusive_group()
    src.add_argument("--dir", type=Path, help="Directory to scan for videos")
    src.add_argument("--csv", type=Path, help="Plan CSV listing videos to process")
    src.add_argument("--web", action="store_true", help="Launch local web UI instead of running")
    src.add_argument("--scan-to-csv", type=Path, metavar="OUT_CSV",
                     help="Walk --dir and write a plan CSV (no encoding). Edit, then re-run with --csv.")

    p.add_argument("--llm", action="store_true",
                   help="Enable optional VLM-based content classification (requires Ollama)")
    p.add_argument("--llm-model", help="Override config llm.model")
    p.add_argument("--llm-endpoint", help="Override config llm.endpoint")
    p.add_argument("--in-place", action="store_true",
                   help="Replace originals after VMAF passes (default: write sibling -compressed.mp4)")
    p.add_argument("--no-vmaf", action="store_true", help="Skip VMAF verification (faster, no safety net)")
    p.add_argument("--output-dir", type=Path,
                   help="Write outputs to this directory instead of beside the source")

    p.add_argument("--config", type=Path, default=Path("config.json"), help="Path to config JSON")
    p.add_argument("--policy", type=Path, default=Path("policy.json"), help="Path to policy JSON")
    p.add_argument("--manifest", type=Path, help="Path to manifest CSV (overrides config)")

    p.add_argument("--retry-failed", action="store_true",
                   help="Re-run files previously marked failed (default: skip them)")
    p.add_argument("--no-recursive", action="store_true", help="With --dir, do not recurse")

    p.add_argument("--web-host", default="127.0.0.1")
    p.add_argument("--web-port", type=int, default=8765)
    p.add_argument("--log-level", help="Override log level (DEBUG/INFO/WARNING/ERROR)")
    p.add_argument("--version", action="version", version=f"videocompress {__version__}")
    return p


def cmd_web(args, config) -> int:
    from .web import run_server
    run_server(
        host=args.web_host, port=args.web_port,
        policy_path=args.policy, config_path=args.config,
    )
    return 0


def cmd_scan_to_csv(args, config) -> int:  # noqa: ARG001
    if not args.dir:
        log.error("--scan-to-csv requires --dir")
        return 2
    items = walk_directory(args.dir, recursive=not args.no_recursive)
    log.info("Found %d candidate videos", len(items))

    from . import probe as probe_mod

    def lookup(item: WorkItem):
        try:
            m = probe_mod.probe(item.path)
            return {
                "width": m.width,
                "height": m.height,
                "bitrate_kbps": m.bitrate_bps // 1000 if m.bitrate_bps else "",
                "size_mb": f"{m.size_bytes / 1_000_000:.1f}",
                "notes": "",
            }
        except Exception as e:
            return {"notes": f"probe failed: {e}"}

    write_plan_csv(items, args.scan_to_csv, metadata_lookup=lookup)
    log.info(
        "Wrote plan CSV to %s — review/edit the 'action' column, then re-run with --csv %s",
        args.scan_to_csv, args.scan_to_csv,
    )
    return 0


def cmd_run(args, config) -> int:
    if args.dir:
        items = walk_directory(args.dir, recursive=not args.no_recursive)
        log.info("Discovered %d videos in %s", len(items), args.dir)
    elif args.csv:
        items = read_plan_csv(args.csv)
        log.info("Loaded %d entries from %s", len(items), args.csv)
    else:
        log.error("No input source. Provide --dir, --csv, --scan-to-csv, or --web. See --help.")
        return 2

    policy = load_policy(args.policy)
    manifest_path = args.manifest or Path(config["manifest_path"])
    manifest = Manifest(manifest_path)

    use_llm = bool(args.llm)
    llm_endpoint = args.llm_endpoint or config["llm"]["endpoint"]
    if use_llm and not classify.health_check(llm_endpoint):
        log.error("LLM endpoint %s is not reachable. Start Ollama (`ollama serve`) "
                  "or run again without --llm.", llm_endpoint)
        return 3

    pipeline_config = PipelineConfig(
        use_llm=use_llm,
        llm_endpoint=llm_endpoint,
        llm_model=args.llm_model or config["llm"]["model"],
        llm_num_frames=int(config["llm"]["num_frames"]),
        llm_timeout_sec=int(config["llm"]["timeout_sec"]),
        in_place=args.in_place or bool(config["behavior"]["in_place"]),
        output_dir=args.output_dir or (Path(config["output_dir"]) if config["output_dir"] else None),
        codec=config["encoder"]["codec"],
        threads=int(config["encoder"]["threads"]),
        vmaf_enabled=(not args.no_vmaf) and bool(config["vmaf"]["enabled"]),
        vmaf_floor_override=config["vmaf"]["floor_override"],
        delete_smaller=bool(config["behavior"]["delete_smaller"]),
    )

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    total = len(items)
    done = skipped = failed = 0
    for i, item in enumerate(items, start=1):
        if _stop_requested:
            log.warning("Aborting before video %d/%d (graceful stop)", i, total)
            break

        existing = manifest.get(item.path)
        if existing:
            if existing.status == "done":
                log.info("[%d/%d] SKIP (already done): %s", i, total, item.path.name)
                skipped += 1
                continue
            if existing.status == "failed" and not args.retry_failed:
                log.info("[%d/%d] SKIP (previous failure; --retry-failed to retry): %s",
                         i, total, item.path.name)
                skipped += 1
                continue

        log.info("[%d/%d] Processing %s", i, total, item.path.name)
        try:
            row = process_video(item, policy, pipeline_config)
        except Exception as e:  # belt-and-suspenders; pipeline.process_video shouldn't raise
            log.exception("Unexpected error on %s", item.path)
            row = ManifestRow(
                input_path=str(item.path), status="failed",
                started_at=now_iso(), finished_at=now_iso(), error=str(e),
            )

        manifest.upsert(row)
        if row.status == "done":
            done += 1
            log.info("  → done. CRF=%s VMAF=%s savings=%s%% decision=%s",
                     row.crf, row.vmaf_score or "n/a", row.savings_pct or "n/a", row.decision)
        elif row.status == "failed":
            failed += 1
            log.error("  → failed: %s", row.error)
        else:
            skipped += 1
            log.info("  → %s (%s)", row.status, row.decision)

    log.info("Summary: %d done, %d skipped, %d failed (of %d total)", done, skipped, failed, total)
    return 0 if failed == 0 else 1


def main(argv=None) -> int:
    parser = build_argparser()
    args = parser.parse_args(argv)
    config = load_config(args.config) if args.config else load_config(None)
    setup_logging(args.log_level or config["behavior"]["log_level"])

    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            log.error("Required tool not found on PATH: %s. Install ffmpeg and re-open the terminal.", tool)
            return 4

    if args.web:
        return cmd_web(args, config)
    if args.scan_to_csv:
        return cmd_scan_to_csv(args, config)
    return cmd_run(args, config)


if __name__ == "__main__":
    sys.exit(main())
