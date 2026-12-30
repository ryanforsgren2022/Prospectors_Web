#!/bin/bash
set -euo pipefail
umask 077
worker_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
source "$worker_dir/../infrastructure/configuration/require-secondary.sh"
export TMPDIR="$AEM_PROCESS_ROOT/acquisition/parcel-worker/tmp"
export SQLITE_TMPDIR="$TMPDIR" CPL_TMPDIR="$TMPDIR"
export PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
export PYTHONPATH="$AEM_PROCESS_ROOT/builds/midwest-shared-v1.0/tools:$AEM_LOCAL_ROOT/python"
export TIPPECANOE_MAX_THREADS=1 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
exec /usr/bin/python3 "$worker_dir/parcel-worker.py" "$@"
