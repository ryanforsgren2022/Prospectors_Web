#!/bin/bash
set -euo pipefail
umask 077
worker_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
# Python checks the mounted UUID, writable path, filesystem identity and reserve
# before any output. Do not mistake findmnt's separate autofs row for a UUID.
source "$worker_dir/../infrastructure/configuration/paths.sh"
export TMPDIR="$AEM_PROCESS_ROOT/acquisition/historic-institutions/tmp"
export SQLITE_TMPDIR="$TMPDIR" CPL_TMPDIR="$TMPDIR"
export PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
export PYTHONPATH="$AEM_LOCAL_ROOT/python"
export TIPPECANOE_MAX_THREADS=1 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
exec /usr/bin/python3 "$worker_dir/institutions-worker.py" "$@"
