#!/usr/bin/env bash
# Runs every test: no root, no real QEMU, Docker or network (stubs); the GUI test uses Qt's offscreen platform.
set -e
cd "$(dirname "$0")"
export QT_QPA_PLATFORM=offscreen PYTHONPATH=..
exec python3 -W ignore -m unittest discover -s . "$@"
