#!/bin/bash
#
# Author: Chanaveer Kadapatti
# Copyright 2017–present Chanaveer Kadapatti
# Licensed under the Apache License, Version 2.0 (see LICENSE).
#
# Video Compress — content-aware video compression.
#
# This is the original entrypoint for backward compatibility. The implementation
# now lives in the `videocompress` Python package; this script is a thin wrapper
# that picks an interpreter and forwards arguments.
#
# Usage:
#   ./convertvideos.sh <legacy.csv>                # legacy: list of paths, one per line
#   ./convertvideos.sh --dir /path/to/videos       # process every video in a directory
#   ./convertvideos.sh --csv plan.csv --llm        # use a plan CSV with VLM classification
#   ./convertvideos.sh --scan-to-csv plan.csv --dir /path  # build a plan, then edit it
#   ./convertvideos.sh --web                       # local web UI
#   ./convertvideos.sh --help                      # full flag reference

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# Pick a Python interpreter. Prefer a project-local virtualenv.
if [ -x ".venv/bin/python" ]; then
    PYTHON=".venv/bin/python"
elif [ -x ".venv/Scripts/python.exe" ]; then
    PYTHON=".venv/Scripts/python.exe"
elif command -v python3 >/dev/null 2>&1; then
    PYTHON="python3"
elif command -v python >/dev/null 2>&1; then
    PYTHON="python"
else
    echo "Error: no Python interpreter found. Install Python 3.10+ and re-run." >&2
    exit 1
fi

# Backward compatibility: a single .csv argument was the legacy contract.
if [ "$#" -eq 1 ] && [[ "$1" == *.csv ]] && [ -f "$1" ]; then
    exec "$PYTHON" -m videocompress.cli --csv "$1"
fi

exec "$PYTHON" -m videocompress.cli "$@"
