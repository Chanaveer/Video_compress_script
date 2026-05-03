# Author: Chanaveer Kadapatti
"""Persistent manifest of processed videos.

The manifest is the audit log AND the resume mechanism. Every processed input
gets one row. On the next run, anything with status='done' is skipped — so
overnight jobs can survive crashes, kills, or power blips.

CSV format is deliberate: portable, diff-able, openable in any spreadsheet.
"""
from __future__ import annotations

import csv
import threading
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional


FIELDS = [
    "input_path",
    "status",                # pending | in_progress | done | failed | skipped
    "started_at",
    "finished_at",
    "width",
    "height",
    "original_bitrate_bps",
    "original_size_bytes",
    "compressed_size_bytes",
    "savings_pct",
    "content_type",
    "motion",
    "detail",
    "classifier",            # vlm | fallback | none
    "rationale",
    "crf",
    "audio_bitrate",
    "vmaf_score",
    "retries",
    "decision",              # committed | sibling | abandoned | skipped-* | failed
    "output_path",
    "error",
]


@dataclass
class ManifestRow:
    input_path: str
    status: str = "pending"
    started_at: str = ""
    finished_at: str = ""
    width: str = ""
    height: str = ""
    original_bitrate_bps: str = ""
    original_size_bytes: str = ""
    compressed_size_bytes: str = ""
    savings_pct: str = ""
    content_type: str = ""
    motion: str = ""
    detail: str = ""
    classifier: str = ""
    rationale: str = ""
    crf: str = ""
    audio_bitrate: str = ""
    vmaf_score: str = ""
    retries: str = ""
    decision: str = ""
    output_path: str = ""
    error: str = ""


class Manifest:
    """Thread-safe append/upsert manifest. Atomically rewrites on each upsert."""

    def __init__(self, path: Path):
        self.path = path
        self._rows: Dict[str, ManifestRow] = {}
        self._lock = threading.Lock()
        if path.exists():
            self._load()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._write_header()

    # ---- public API ----
    def is_done(self, path: Path) -> bool:
        with self._lock:
            row = self._rows.get(self._key(str(path)))
            return bool(row and row.status == "done")

    def get(self, path: Path) -> Optional[ManifestRow]:
        with self._lock:
            return self._rows.get(self._key(str(path)))

    def upsert(self, row: ManifestRow) -> None:
        with self._lock:
            self._rows[self._key(row.input_path)] = row
            self._flush()

    def all_rows(self) -> List[ManifestRow]:
        with self._lock:
            return list(self._rows.values())

    # ---- internals ----
    @staticmethod
    def _key(path_str: str) -> str:
        try:
            return str(Path(path_str).resolve()).lower() if path_str else ""
        except OSError:
            return path_str.lower()

    def _write_header(self) -> None:
        with open(self.path, "w", newline="", encoding="utf-8") as f:
            csv.DictWriter(f, fieldnames=FIELDS).writeheader()

    def _load(self) -> None:
        with open(self.path, "r", newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                key = self._key(row.get("input_path", ""))
                if not key:
                    continue
                self._rows[key] = ManifestRow(**{k: row.get(k, "") for k in FIELDS})

    def _flush(self) -> None:
        # Atomic: write to a sibling .tmp and replace.
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        with open(tmp, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=FIELDS)
            writer.writeheader()
            for row in self._rows.values():
                writer.writerow(asdict(row))
        tmp.replace(self.path)


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
