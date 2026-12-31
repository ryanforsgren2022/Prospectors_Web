#!/bin/bash
set -euo pipefail
umask 077
source "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/../../configuration/paths.sh"
cd "$AEM_LOCAL_ROOT"
export PATH="$AEM_LOCAL_ROOT/bin:$AEM_RUNTIME/node_modules/.bin:$AEM_TOOLS/pg18/usr/lib/postgresql/18/bin:$PATH"
export LD_LIBRARY_PATH="$AEM_TOOLS/pg18/usr/lib/x86_64-linux-gnu"
export PGHOST="$AEM_STATE" PGPORT=55438 PGDATA="$AEM_STATE/postgres" PGDATABASE=aem
export AEM_ORIGIN=http://localhost:8780
export AEM_DATA_GATE_ENFORCED=1 PYTHONPATH="$PWD/python:$AEM_ROOT/infrastructure/backend" PYTHONDONTWRITEBYTECODE=1
