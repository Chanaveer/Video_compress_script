# Author: Chanaveer Kadapatti
"""Discover videos to process.

Two input sources are supported and produce a uniform list of WorkItems:
  1. A directory tree (recursive by default).
  2. A plan CSV — either a simple list of paths, or a richer plan with
     per-row overrides (action, crf_override, audio_bitrate_override).
"""
from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional

VIDEO_EXTENSIONS = {
    ".mp4", ".mov", ".mkv", ".avi", ".webm",
    ".m4v", ".mpg", ".mpeg", ".wmv", ".flv",
}


@dataclass
class WorkItem:
    path: Path
    action: str = "compress"                          # 'compress' | 'skip'
    crf_override: Optional[int] = None
    audio_bitrate_override: Optional[str] = None


def walk_directory(root: Path, recursive: bool = True) -> List[WorkItem]:
    if not root.exists():
        raise FileNotFoundError(f"Directory not found: {root}")
    if not root.is_dir():
        raise NotADirectoryError(f"Not a directory: {root}")

    items: List[WorkItem] = []
    iterator = root.rglob("*") if recursive else root.iterdir()
    for p in iterator:
        if not p.is_file():
            continue
        if p.suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        # Don't pick up our own outputs as new work.
        if p.stem.endswith("-compressed"):
            continue
        items.append(WorkItem(path=p.resolve()))
    items.sort(key=lambda w: str(w.path))
    return items


def read_plan_csv(csv_path: Path) -> List[WorkItem]:
    """Read a plan CSV. Two formats accepted:

    Header form (recommended) — first row contains 'file_path' (or 'path')
    plus optional columns 'action', 'crf_override', 'audio_bitrate_override'.

    Bare form — no header, one path per line in the first column.
    """
    if not csv_path.exists():
        raise FileNotFoundError(f"CSV not found: {csv_path}")

    items: List[WorkItem] = []
    with open(csv_path, "r", newline="", encoding="utf-8") as f:
        sample = f.read(4096)
        f.seek(0)
        first_line = sample.splitlines()[0].lower() if sample else ""
        is_header = "file_path" in first_line or first_line.startswith("path,")

        if is_header:
            reader = csv.DictReader(f)
            for row in reader:
                path_str = (row.get("file_path") or row.get("path") or "").strip()
                if not path_str:
                    continue
                items.append(WorkItem(
                    path=Path(path_str).resolve(),
                    action=(row.get("action") or "compress").strip().lower() or "compress",
                    crf_override=_parse_int(row.get("crf_override")),
                    audio_bitrate_override=(row.get("audio_bitrate_override") or "").strip() or None,
                ))
        else:
            reader = csv.reader(f)
            for row in reader:
                if not row or not row[0].strip():
                    continue
                items.append(WorkItem(path=Path(row[0].strip()).resolve()))
    return items


def write_plan_csv(
    items: List[WorkItem],
    csv_path: Path,
    metadata_lookup: Optional[Callable[[WorkItem], dict]] = None,
) -> None:
    """Write a plan CSV. Optionally enrich each row with probe metadata.

    Used by --scan-to-csv: produces a CSV the user can open in a spreadsheet,
    edit (set 'action' to 'skip', set CRF overrides), and pass back via --csv.
    """
    fieldnames = [
        "file_path", "action", "crf_override", "audio_bitrate_override",
        "width", "height", "bitrate_kbps", "size_mb", "notes",
    ]
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for item in items:
            row = {
                "file_path": str(item.path),
                "action": item.action,
                "crf_override": item.crf_override or "",
                "audio_bitrate_override": item.audio_bitrate_override or "",
                "width": "", "height": "", "bitrate_kbps": "", "size_mb": "", "notes": "",
            }
            if metadata_lookup:
                extras = metadata_lookup(item) or {}
                for k, v in extras.items():
                    if k in fieldnames:
                        row[k] = v
            writer.writerow(row)


def _parse_int(value) -> Optional[int]:
    if value is None or str(value).strip() == "":
        return None
    try:
        return int(str(value).strip())
    except ValueError:
        return None
