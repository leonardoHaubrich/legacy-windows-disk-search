#!/bin/sh
# Rebuilds docs/assets/demo.gif and docs/assets/demo.mp4 from docs/demo/session.json.
# Needs vhs, ffmpeg and python3 (brew install vhs ffmpeg); gifsicle is optional. Run from anywhere.
set -eu
repo=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
cd "$repo"
raw=docs/demo/raw.gif
trap 'rm -f "$raw"' EXIT
vhs docs/demo/demo.tape
python3 docs/demo/compose.py "$raw" --outdir docs/assets
