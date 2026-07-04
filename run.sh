#!/usr/bin/env sh
set -eu

: "${HOST:=0.0.0.0}"
: "${PORT:=8000}"
export HOST PORT

python3 app.py
