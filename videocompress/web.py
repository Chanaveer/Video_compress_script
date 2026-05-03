# Author: Chanaveer Kadapatti
"""Local web UI for kicking off and monitoring compression jobs.

Single-job by design: running multiple concurrent encodes from a UI on a
local machine is a footgun (CPU contention, manifest races). The UI accepts
one job; Stop is a soft stop — the current video finishes before the loop exits.
"""
from __future__ import annotations

import csv
import logging
import threading
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from . import classify
from . import probe as probe_mod
from .discover import read_plan_csv, walk_directory, write_plan_csv, WorkItem
from .manifest import Manifest, ManifestRow, now_iso
from .pipeline import PipelineConfig, process_video
from .policy import load_policy

log = logging.getLogger(__name__)

# Module-level run state.
_state = {
    "job_running": False,
    "stop_requested": False,
    "current_file": None,
    "progress": {"done": 0, "skipped": 0, "failed": 0, "total": 0},
    "manifest_path": None,
    "log_lines": [],
}
_state_lock = threading.Lock()


def _project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def make_app(policy_path: Path, config_path: Path) -> FastAPI:
    from .cli import DEFAULTS, load_config

    app = FastAPI(title="Video Compress")
    templates_dir = _project_root() / "web" / "templates"
    templates = Jinja2Templates(directory=str(templates_dir))

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        return templates.TemplateResponse("index.html", {"request": request})

    @app.post("/api/scan")
    def scan(payload: dict):
        directory = Path(str(payload.get("dir", ""))).expanduser()
        if not directory.is_dir():
            raise HTTPException(400, f"Not a directory: {directory}")
        items = walk_directory(directory, recursive=bool(payload.get("recursive", True)))
        previews = []
        for it in items[:500]:
            try:
                m = probe_mod.probe(it.path)
                previews.append({
                    "path": str(it.path),
                    "width": m.width, "height": m.height,
                    "bitrate_kbps": m.bitrate_bps // 1000 if m.bitrate_bps else None,
                    "size_mb": round(m.size_bytes / 1_000_000, 1),
                })
            except Exception as e:
                previews.append({"path": str(it.path), "error": str(e)})
        return {"count": len(items), "items": previews, "truncated": len(items) > 500}

    @app.post("/api/llm-check")
    def llm_check(payload: dict):
        endpoint = str(payload.get("endpoint") or "http://localhost:11434")
        return {"ok": classify.health_check(endpoint), "endpoint": endpoint}

    @app.post("/api/scan-to-csv")
    def scan_to_csv(payload: dict):
        directory = Path(str(payload.get("dir", ""))).expanduser()
        out_csv = Path(str(payload.get("output_csv", ""))).expanduser()
        if not directory.is_dir():
            raise HTTPException(400, f"Not a directory: {directory}")
        if not str(out_csv):
            raise HTTPException(400, "output_csv is required")
        items = walk_directory(directory, recursive=bool(payload.get("recursive", True)))

        def lookup(it: WorkItem):
            try:
                m = probe_mod.probe(it.path)
                return {
                    "width": m.width, "height": m.height,
                    "bitrate_kbps": m.bitrate_bps // 1000 if m.bitrate_bps else "",
                    "size_mb": f"{m.size_bytes/1_000_000:.1f}", "notes": "",
                }
            except Exception as e:
                return {"notes": f"probe failed: {e}"}

        write_plan_csv(items, out_csv, metadata_lookup=lookup)
        return {"count": len(items), "csv": str(out_csv)}

    @app.post("/api/start")
    def start(payload: dict):
        with _state_lock:
            if _state["job_running"]:
                raise HTTPException(409, "A job is already running")
            _state["job_running"] = True
            _state["stop_requested"] = False
            _state["current_file"] = None
            _state["progress"] = {"done": 0, "skipped": 0, "failed": 0, "total": 0}
            _state["log_lines"] = []

        config = load_config(config_path) if config_path.exists() else dict(DEFAULTS)
        thread = threading.Thread(
            target=_run_job, args=(payload, config, policy_path), daemon=True,
        )
        thread.start()
        return {"started": True}

    @app.post("/api/stop")
    def stop():
        with _state_lock:
            _state["stop_requested"] = True
        return {"stopping": True}

    @app.get("/api/status")
    def status():
        with _state_lock:
            return {
                "running": _state["job_running"],
                "current_file": _state["current_file"],
                "progress": dict(_state["progress"]),
                "log_tail": list(_state["log_lines"][-50:]),
            }

    @app.get("/api/manifest")
    def manifest():
        path = _state.get("manifest_path") or Path("manifest.csv")
        path = Path(path)
        if not path.exists():
            return {"rows": []}
        with open(path, "r", newline="", encoding="utf-8") as f:
            return {"rows": list(csv.DictReader(f))}

    return app


def _log_to_state(msg: str) -> None:
    with _state_lock:
        _state["log_lines"].append(f"[{now_iso()}] {msg}")
        if len(_state["log_lines"]) > 1000:
            _state["log_lines"] = _state["log_lines"][-1000:]


def _run_job(payload: dict, config: dict, policy_path: Path) -> None:
    try:
        if payload.get("csv"):
            items = read_plan_csv(Path(str(payload["csv"])).expanduser())
        else:
            d = Path(str(payload["dir"])).expanduser()
            items = walk_directory(d, recursive=bool(payload.get("recursive", True)))

        policy = load_policy(policy_path)
        manifest_path = Path(str(payload.get("manifest") or config["manifest_path"])).expanduser()
        with _state_lock:
            _state["manifest_path"] = manifest_path
        manifest = Manifest(manifest_path)

        use_llm = bool(payload.get("use_llm", False))
        llm_endpoint = str(payload.get("llm_endpoint") or config["llm"]["endpoint"])
        if use_llm and not classify.health_check(llm_endpoint):
            _log_to_state(f"LLM endpoint {llm_endpoint} not reachable; aborting.")
            return

        pcfg = PipelineConfig(
            use_llm=use_llm,
            llm_endpoint=llm_endpoint,
            llm_model=str(payload.get("llm_model") or config["llm"]["model"]),
            llm_num_frames=int(config["llm"]["num_frames"]),
            llm_timeout_sec=int(config["llm"]["timeout_sec"]),
            in_place=bool(payload.get("in_place", config["behavior"]["in_place"])),
            output_dir=(Path(str(payload["output_dir"])).expanduser()
                        if payload.get("output_dir")
                        else (Path(config["output_dir"]) if config["output_dir"] else None)),
            codec=config["encoder"]["codec"],
            threads=int(config["encoder"]["threads"]),
            vmaf_enabled=bool(payload.get("vmaf_enabled", config["vmaf"]["enabled"])),
            vmaf_floor_override=config["vmaf"]["floor_override"],
            delete_smaller=bool(config["behavior"]["delete_smaller"]),
        )

        with _state_lock:
            _state["progress"]["total"] = len(items)

        retry_failed = bool(payload.get("retry_failed", False))
        for i, item in enumerate(items, start=1):
            with _state_lock:
                if _state["stop_requested"]:
                    _log_to_state(f"Stop requested before video {i}/{len(items)}")
                    break
                _state["current_file"] = str(item.path)

            existing = manifest.get(item.path)
            if existing:
                if existing.status == "done":
                    _log_to_state(f"[{i}/{len(items)}] SKIP (done): {item.path.name}")
                    with _state_lock:
                        _state["progress"]["skipped"] += 1
                    continue
                if existing.status == "failed" and not retry_failed:
                    _log_to_state(f"[{i}/{len(items)}] SKIP (previous failure): {item.path.name}")
                    with _state_lock:
                        _state["progress"]["skipped"] += 1
                    continue

            _log_to_state(f"[{i}/{len(items)}] Processing {item.path.name}")
            try:
                row = process_video(item, policy, pcfg)
            except Exception as e:
                log.exception("Pipeline error on %s", item.path)
                row = ManifestRow(
                    input_path=str(item.path), status="failed",
                    started_at=now_iso(), finished_at=now_iso(), error=str(e),
                )

            manifest.upsert(row)
            with _state_lock:
                if row.status == "done":
                    _state["progress"]["done"] += 1
                elif row.status == "failed":
                    _state["progress"]["failed"] += 1
                else:
                    _state["progress"]["skipped"] += 1
            _log_to_state(f"  → {row.status} ({row.decision or row.error or 'ok'})")

    except Exception as e:
        log.exception("Job thread crashed")
        _log_to_state(f"FATAL: {e}")
    finally:
        with _state_lock:
            _state["job_running"] = False
            _state["current_file"] = None


def run_server(host: str, port: int, policy_path: Path, config_path: Path) -> None:
    import uvicorn
    app = make_app(policy_path, config_path)
    log.info("Starting web UI on http://%s:%d", host, port)
    uvicorn.run(app, host=host, port=port, log_level="info")
