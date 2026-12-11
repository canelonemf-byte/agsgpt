#!/usr/bin/env bash
set -euo pipefail

# Prometheus multiprocess metrics use a tmpfs and are intentionally reset per app start.
export PROMETHEUS_MULTIPROC_DIR="${PROMETHEUS_MULTIPROC_DIR:-/tmp/prometheus_metrics}"
mkdir -p "$PROMETHEUS_MULTIPROC_DIR"
find "$PROMETHEUS_MULTIPROC_DIR" -mindepth 1 -delete

# Circuit state is persistent in the mounted Docker volume; never delete it on restart.
export AGSGPT_CIRCUIT_DB="${AGSGPT_CIRCUIT_DB:-/var/lib/agsgpt/circuit.sqlite3}"
mkdir -p "$(dirname "$AGSGPT_CIRCUIT_DB")"

exec gunicorn app.main:app -c gunicorn_conf.py
