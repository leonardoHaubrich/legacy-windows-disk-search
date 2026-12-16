#!/bin/sh
# Builds this case's synthetic disk image (basic-ntfs-disk.img) into the working folder, or into $1.
# Needs a clone of the repository (make_fixtures.py imports tests/builders_*.py) and python3 3.9+;
# the basic image also needs pdftoppm (poppler). Set LWDS_REPO if this folder was copied elsewhere.
set -eu
case_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
repo=${LWDS_REPO:-$(CDPATH= cd -- "$case_dir/../.." && pwd)}
dest=${1:-$PWD}
exec python3 -I "$repo/evals/make_fixtures.py" "$dest" --only basic
