#!/bin/sh
# One command: start a real local PostgreSQL 16 lab, run examples/quickstart.yaml against it
# with real SQL, and print where the evidence bundle and HTML report are.
#
#   scripts/quickstart.sh            Docker if `docker compose` works, else a local PostgreSQL
#   scripts/quickstart.sh docker     postgres:16 via docker compose; ClusterScope in a container
#   scripts/quickstart.sh local      scripts/local-pg.sh (needs PostgreSQL binaries, no root)
#
# The lab password is a throwaway (default clusterscope-lab); override it with
# CLUSTERSCOPE_PG_PASSWORD. Tear down with `make lab-down`.
set -eu

cd "$(dirname "$0")/.."
export CLUSTERSCOPE_PG_PASSWORD="${CLUSTERSCOPE_PG_PASSWORD:-clusterscope-lab}"
SCENARIO=examples/quickstart.yaml

how=${1:-auto}
if [ "$how" = auto ]; then
    if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
        how=docker
    else
        how=local
    fi
fi

case "$how" in
docker)
    echo "==> Starting postgres:16 on 127.0.0.1:5433 (docker compose)"
    export CLUSTERSCOPE_UID="$(id -u)" CLUSTERSCOPE_GID="$(id -g)"
    mkdir -p bundles
    docker compose up -d --wait postgres
    docker compose build clusterscope
    echo "==> Running $SCENARIO (real SQL, about 70 s)"
    docker compose run --rm clusterscope run "$SCENARIO"
    ;;
local)
    if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
        echo "quickstart: needs python3 3.11 or later (or Docker)" >&2
        exit 2
    fi
    echo "==> Starting a local PostgreSQL lab on 127.0.0.1:5433 (scripts/local-pg.sh)"
    scripts/local-pg.sh up
    echo "==> Running $SCENARIO (real SQL, about 70 s)"
    python3 -m clusterscope run "$SCENARIO"
    ;;
*)
    echo "usage: scripts/quickstart.sh [auto|docker|local]" >&2
    exit 2
    ;;
esac
