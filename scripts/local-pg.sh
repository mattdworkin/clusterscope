#!/bin/sh
# A throwaway local PostgreSQL lab for ClusterScope, without Docker and without root.
#
#   scripts/local-pg.sh up        initdb (first time only), start, create database yugabyte
#   scripts/local-pg.sh start     start an existing lab (waits until it accepts connections)
#   scripts/local-pg.sh stop      clean shutdown (pg_ctl -m fast)
#   scripts/local-pg.sh crash     simulated crash: pg_ctl -m immediate, so the next start
#                                 runs real crash recovery from the WAL
#   scripts/local-pg.sh status
#   scripts/local-pg.sh destroy   stop and delete the lab's data directory
#
# It listens on 127.0.0.1 only, as user "yugabyte" with SCRAM-SHA-256 and the password in
# CLUSTERSCOPE_PG_PASSWORD (default: clusterscope-lab, a throwaway lab password).
#
# Environment:
#   PG_BIN                  directory with initdb/pg_ctl/psql (default: pg_config --bindir,
#                           else the newest /usr/lib/postgresql/*/bin, else PATH)
#   CLUSTERSCOPE_LAB_DIR    state directory (default: .quickstart in the repo). Put it on a
#                           real disk, not tmpfs, if you care about fsync behaviour.
#   CLUSTERSCOPE_LAB_PORT   default 5433, as in examples/quickstart.yaml
set -eu

ROOT=$(cd "$(dirname "$0")/.." && pwd)
LAB=${CLUSTERSCOPE_LAB_DIR:-$ROOT/.quickstart}
PORT=${CLUSTERSCOPE_LAB_PORT:-5433}
PASSWORD=${CLUSTERSCOPE_PG_PASSWORD:-clusterscope-lab}

if [ -z "${PG_BIN:-}" ]; then
    if command -v pg_config >/dev/null 2>&1; then
        PG_BIN=$(pg_config --bindir)
    else
        PG_BIN=$(ls -d /usr/lib/postgresql/*/bin 2>/dev/null | sort -V | tail -n 1)
    fi
fi
tool() {
    if [ -n "${PG_BIN:-}" ] && [ -x "$PG_BIN/$1" ]; then
        echo "$PG_BIN/$1"
    elif command -v "$1" >/dev/null 2>&1; then
        command -v "$1"
    else
        echo "local-pg: $1 not found. Install PostgreSQL (e.g. apt install postgresql) or set PG_BIN." >&2
        exit 2
    fi
}

mkdir -p "$LAB"
LAB=$(cd "$LAB" && pwd)
DATA=$LAB/pgdata
LOG=$LAB/postgres.log

start() {
    "$(tool pg_ctl)" -D "$DATA" -l "$LOG" -w -t 60 \
        -o "-p $PORT -k $LAB -c listen_addresses=127.0.0.1" start >/dev/null
}

case "${1:-}" in
up)
    if [ ! -f "$DATA/PG_VERSION" ]; then
        umask 077
        printf '%s\n' "$PASSWORD" > "$LAB/pwfile"
        "$(tool initdb)" -D "$DATA" -U yugabyte --auth=scram-sha-256 \
            --pwfile="$LAB/pwfile" -E UTF8 >"$LAB/initdb.log" 2>&1 \
            || { rm -f "$LAB/pwfile"; cat "$LAB/initdb.log" >&2; exit 1; }
        rm -f "$LAB/pwfile"
    fi
    "$(tool pg_ctl)" -D "$DATA" status >/dev/null 2>&1 || start
    PGPASSWORD=$PASSWORD "$(tool psql)" -h 127.0.0.1 -p "$PORT" -U yugabyte -d postgres \
        -Atqc "SELECT 1 FROM pg_database WHERE datname = 'yugabyte'" | grep -q 1 \
        || PGPASSWORD=$PASSWORD "$(tool psql)" -h 127.0.0.1 -p "$PORT" -U yugabyte \
            -d postgres -qc "CREATE DATABASE yugabyte"
    echo "local-pg: $("$(tool postgres)" --version) on 127.0.0.1:$PORT, data in $DATA"
    ;;
start) start ;;
stop) "$(tool pg_ctl)" -D "$DATA" -m fast -w stop >/dev/null ;;
crash) "$(tool pg_ctl)" -D "$DATA" -m immediate -w stop >/dev/null ;;
status) "$(tool pg_ctl)" -D "$DATA" status ;;
destroy)
    "$(tool pg_ctl)" -D "$DATA" status >/dev/null 2>&1 \
        && "$(tool pg_ctl)" -D "$DATA" -m fast -w stop >/dev/null
    rm -rf "$DATA" "$LOG" "$LAB/initdb.log"
    rmdir "$LAB" 2>/dev/null || true
    ;;
*)
    sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'
    exit 2
    ;;
esac
