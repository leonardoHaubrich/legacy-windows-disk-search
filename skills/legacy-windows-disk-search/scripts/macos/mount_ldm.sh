#!/bin/bash
# Mount the NTFS volumes of a Windows dynamic disk (LDM) read-only on macOS.
# ldmcat (macFUSE) exposes each LDM volume as a flat image; ntfs-3g mounts each image read-only.
# The extent map comes from disk_probe.py; a volume is mounted only if its NTFS backup boot
# sector (last sector) matches sector 0, which proves the extents are in the right order.
#
# Usage:
#   sudo ./mount_ldm.sh /dev/diskN              mount every readable LDM volume
#   sudo ./mount_ldm.sh --unmount /dev/diskN    unmount them again
# Example:
#   diskutil list external        # find the dynamic disk, e.g. disk4
#   sudo ./mount_ldm.sh /dev/disk4
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
PROBE="$HERE/../disk_probe.py"
USER_UID="${SUDO_UID:-$(id -u)}"
USER_GID="${SUDO_GID:-$(id -g)}"
LDMCAT="${LDMCAT:-}"   # optional prebuilt binary; must be root-owned and not group/world-writable

die() { echo "error: $*" >&2; exit 1; }
usage() { sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-2}"; }

find_tool() {  # sudo drops Homebrew from PATH, so look in the usual prefixes too
  local name="$1" dir
  command -v "$name" 2>/dev/null && return 0
  for dir in /opt/homebrew/bin /usr/local/bin /opt/homebrew/sbin /usr/local/sbin; do
    [ -x "$dir/$name" ] && { echo "$dir/$name"; return 0; }
  done
  return 1
}

UNMOUNT=0
[ "${1:-}" = "--unmount" ] && { UNMOUNT=1; shift; }
case "${1:-}" in -h|--help) usage 0 ;; "") usage 2 ;; esac
[ "$(uname -s)" = Darwin ] || die "macOS only (Linux: use ldmtool; Windows reads dynamic disks natively)"

DISK="$(basename "$1")"; DISK="${DISK#r}"          # disk4 from /dev/disk4 or /dev/rdisk4
[[ "$DISK" =~ ^disk[0-9]+$ ]] || die "expected a whole disk like /dev/disk4, got $1"
RAW="/dev/r$DISK"
RAWMP="/Volumes/.ldmcat-$DISK"
PREFIX="/Volumes/LDM-$DISK-"

if [ "$UNMOUNT" = 1 ]; then
  for mp in "$PREFIX"*; do
    [ -d "$mp" ] || continue
    if mount | grep -q " on $mp "; then umount "$mp" && echo "unmounted $mp"; fi
    rmdir "$mp" 2>/dev/null || true
  done
  if mount | grep -q " on $RAWMP "; then umount "$RAWMP" && echo "unmounted $RAWMP"; fi
  rmdir "$RAWMP" 2>/dev/null || true
  exit 0
fi

[ "$(id -u)" = 0 ] || die "run with sudo (raw device access and allow_other need root)"
NTFS3G="$(find_tool ntfs-3g)" || die "ntfs-3g not found. Install: brew install --cask macfuse && brew install gromgit/fuse/ntfs-3g-mac"
PY="$(find_tool python3)" || die "python3 not found"
# ldmcat runs as root next to the evidence device, so never run a binary the user could swap:
# build a fresh copy in a root-owned temp dir each run (the running daemon survives its removal).
if [ -n "$LDMCAT" ]; then
  [ -x "$LDMCAT" ] || die "LDMCAT=$LDMCAT is not an executable file"
  [ "$(stat -f %u "$LDMCAT")" = 0 ] || die "LDMCAT=$LDMCAT must be owned by root"
  case "$(stat -f %Lp "$LDMCAT")" in *[2367]?|*[2367]) die "LDMCAT=$LDMCAT is group/world-writable" ;; esac
else
  [ -f /usr/local/include/fuse/fuse.h ] || die "macFUSE headers missing. Install: brew install --cask macfuse"
  BUILD_DIR="$(mktemp -d /tmp/lwds-ldmcat.XXXXXXXX)" || die "mktemp failed"
  trap 'rm -rf "$BUILD_DIR"' EXIT
  LDMCAT="$BUILD_DIR/ldmcat"
  echo "building ldmcat from $HERE/ldmcat.c..."
  cc -O2 -Wall -D_FILE_OFFSET_BITS=64 -I/usr/local/include/fuse -o "$LDMCAT" "$HERE/ldmcat.c" \
     -L/usr/local/lib -lfuse || die "could not build ldmcat"
fi

SPEC="$("$PY" -I "$PROBE" "$RAW" --ldmcat-spec)" || die "no LDM volumes found on $RAW (see: $PY $PROBE $RAW)"
BASE="$("$PY" -I "$PROBE" "$RAW" --ldmcat-base)" || die "could not read logical_disk_start"
echo "SPEC: $SPEC  (base sector $BASE)"

mkdir -p "$RAWMP"
if ! mount | grep -q " on $RAWMP "; then
  "$LDMCAT" -b "$BASE" "$RAW" "$SPEC" "$RAWMP" -o "allow_other,volname=ldmcat-$DISK"
  for _ in 1 2 3 4 5; do [ -n "$(ls "$RAWMP" 2>/dev/null)" ] && break; sleep 1; done
fi

sector() { dd if="$1" bs=512 count=1 skip="$2" 2>/dev/null; }
for img in "$RAWMP"/*; do
  [ -f "$img" ] || continue
  name="$(basename "$img")"
  oem="$(sector "$img" 0 | dd bs=1 skip=3 count=8 2>/dev/null)"
  if [ "$oem" != "NTFS    " ]; then
    echo "$name: not NTFS (OEM id '$oem'); raw image stays readable at $img"
    continue
  fi
  boot="$(sector "$img" 0 | shasum)"
  last=$(( $(stat -f %z "$img") / 512 - 1 ))
  total=$(sector "$img" 0 | od -An -t u8 -j 40 -N 8 | tr -d ' ')   # NTFS total_sectors
  if [ "$boot" != "$(sector "$img" "$last" | shasum)" ] && [ "$boot" != "$(sector "$img" "$total" | shasum)" ]; then
    echo "$name: backup boot sector does NOT match; extent map may be wrong. Not mounting." >&2
    continue
  fi
  mp="$PREFIX$name"
  if mount | grep -q " on $mp "; then echo "$name: already mounted at $mp"; continue; fi
  mkdir -p "$mp"
  "$NTFS3G" "$img" "$mp" -o "ro,allow_other,uid=$USER_UID,gid=$USER_GID,volname=LDM-$name"
  echo "$name: backup boot sector OK, mounted read-only at $mp"
done
echo "unmount with: sudo $0 --unmount /dev/$DISK"
