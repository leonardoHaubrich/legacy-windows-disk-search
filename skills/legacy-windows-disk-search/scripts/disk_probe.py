"""List attached disks, or probe one disk/image: partitions, LDM volumes, filesystems, tool arguments.

Examples:
  python3 disk_probe.py --list
  sudo python3 disk_probe.py /dev/rdisk4
  python3 disk_probe.py disk.img --json
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import argparse  # noqa: E402
import json  # noqa: E402
import shlex  # noqa: E402
import subprocess  # noqa: E402
from typing import Any, Dict, List, Optional, Sequence  # noqa: E402

from lwds import deps  # noqa: E402
from lwds import ldm as ldm_mod  # noqa: E402
from lwds import partitions as pt  # noqa: E402
from lwds import rawio, volume  # noqa: E402

EPILOG = """examples:
  python3 disk_probe.py --list                 # attached disks and the raw device to use
  sudo python3 disk_probe.py /dev/rdisk4       # partitions, volumes and ntfs_tool.py arguments
  python3 disk_probe.py disk.img --json        # machine-readable
  python3 disk_probe.py /dev/rdisk4 --ldmcat-spec   # SPEC for macos/mount_ldm.sh
"""


# ---------------------------------------------------------------- --list

def run_command(cmd: Sequence[str]) -> str:
    """Run a listing command and return its stdout (raises OSError/CalledProcessError)."""
    return subprocess.run(list(cmd), capture_output=True, check=True, text=True).stdout


def plist_loads(data: bytes) -> Any:
    """Parse plist bytes; raise ValueError when the data is bad or plistlib is unusable.

    plistlib is imported here, not at the top: it needs pyexpat, which is broken in some
    Python builds, and probing an image must still work there.
    """
    try:
        import plistlib
    except ImportError as exc:
        first = (str(exc).splitlines() or [type(exc).__name__])[0]
        raise ValueError(f"plistlib is unavailable in this Python ({first}); run 'diskutil list "
                         "external' instead and use /dev/rdiskN as the source") from exc
    try:
        return plistlib.loads(data)
    except Exception as exc:  # InvalidFileException, ExpatError, ...
        raise ValueError(f"unreadable diskutil plist: {exc}") from exc


def parse_diskutil(plist_bytes: bytes, info: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Turn 'diskutil list -plist' output (+ per-disk 'diskutil info -plist') into disk rows."""
    data = plist_loads(plist_bytes)
    rows = []
    for disk in data.get("AllDisksAndPartitions", []):
        ident = disk.get("DeviceIdentifier", "")
        meta = info.get(ident, {})
        parts = [p.get("Content", "") for p in disk.get("Partitions", [])]
        rows.append({
            "device": f"/dev/r{ident}", "size": disk.get("Size"),
            "model": meta.get("MediaName", ""), "transport": meta.get("BusProtocol", ""),
            "content": disk.get("Content", ""), "partitions": [p for p in parts if p]})
    return rows


def parse_lsblk(text: str) -> List[Dict[str, Any]]:
    """Turn 'lsblk -J -b -o NAME,SIZE,MODEL,TRAN,TYPE,FSTYPE' output into disk rows."""
    rows = []
    for dev in json.loads(text).get("blockdevices", []):
        if dev.get("type") != "disk":
            continue
        kids = [f"{c.get('name')}:{c.get('fstype') or '-'}" for c in dev.get("children") or []]
        rows.append({"device": f"/dev/{dev.get('name')}", "size": int(dev.get("size") or 0),
                     "model": (dev.get("model") or "").strip(), "transport": dev.get("tran") or "",
                     "content": dev.get("fstype") or "", "partitions": kids})
    return rows


def parse_get_disk(text: str) -> List[Dict[str, Any]]:
    """Turn PowerShell 'Get-Disk | ConvertTo-Json' output (object or list) into disk rows."""
    data = json.loads(text) if text.strip() else []
    if isinstance(data, dict):
        data = [data]
    return [{"device": f"\\\\.\\PhysicalDrive{d.get('Number')}", "size": d.get("Size"),
             "model": d.get("FriendlyName") or d.get("Model") or "", "transport": str(d.get("BusType", "")),
             "content": str(d.get("PartitionStyle", "")), "partitions": []} for d in data]


def list_disks(os_key: str, all_disks: bool = False) -> List[Dict[str, Any]]:
    """Return attached disks for this OS (external only on macOS unless all_disks)."""
    if os_key == "macos":
        out = subprocess.run(["diskutil", "list", "-plist"] + ([] if all_disks else ["external"]),
                             capture_output=True, check=True).stdout
        idents = [d.get("DeviceIdentifier", "") for d in plist_loads(out).get("AllDisksAndPartitions", [])]
        info = {}
        for ident in idents:
            try:
                info[ident] = plist_loads(subprocess.run(
                    ["diskutil", "info", "-plist", ident], capture_output=True, check=True).stdout)
            except (OSError, subprocess.CalledProcessError, ValueError):
                info[ident] = {}
        return parse_diskutil(out, info)
    if os_key == "windows":
        return parse_get_disk(run_command(["powershell", "-NoProfile", "-Command",
                                           "Get-Disk | Select-Object Number,FriendlyName,Size,BusType,"
                                           "PartitionStyle | ConvertTo-Json"]))
    return parse_lsblk(run_command(["lsblk", "-J", "-b", "-o", "NAME,SIZE,MODEL,TRAN,TYPE,FSTYPE"]))


def print_disks(rows: List[Dict[str, Any]], out: Any) -> None:
    """Print disk rows with the raw device path to pass as --source."""
    if not rows:
        out.write("no external disks found (macOS: add --all to include internal disks)\n")
        return
    out.write("device (use as --source)\tsize\tbus\tmodel\tcontents\n")
    for r in rows:
        out.write(f"{r['device']}\t{pt.human_size(r['size'])}\t{r['transport'] or '-'}\t"
                  f"{r['model'] or '-'}\t{', '.join(r['partitions']) or r['content'] or '-'}\n")


# ---------------------------------------------------------------- probe

def permission_hint(source: str, os_key: str) -> str:
    """Return the per-OS fix for 'permission denied' on a raw device."""
    if os_key == "macos":
        return (f"permission denied on {source}. Run the command with sudo, or grant read-only access "
                f"until the disk is re-attached: sudo chmod o+r {source}")
    if os_key == "linux":
        return (f"permission denied on {source}. Run with sudo, or grant read access: "
                f"sudo setfacl -m u:$USER:r {source}")
    return f"permission denied on {source}. Open an elevated terminal (Run as administrator)."


def quote_arg(arg: str, os_key: str) -> str:
    """Quote one shell argument for the user's OS."""
    return subprocess.list2cmdline([arg]) if os_key == "windows" else shlex.quote(arg)


def probe(reader: rawio.RawReader) -> Dict[str, Any]:
    """Return the probe report of an open source as a JSON-ready dict."""
    disc = volume.discover(reader)
    lay = disc.layout
    report: Dict[str, Any] = {
        "source": reader.path, "size": reader.size, "sector_size": lay.sector_size,
        "device": reader.is_device, "table": lay.scheme, "protective_mbr": lay.protective_mbr,
        "disk_guid": lay.disk_guid, "notes": list(lay.notes),
        "partitions": [{"number": p.number, "start": p.start, "sectors": p.sectors,
                        "size": p.sectors * lay.sector_size, "type": p.type_code,
                        "type_name": p.type_name, "name": p.name, "fs": p.fs,
                        "scheme": p.scheme, "container": p.container} for p in lay.partitions],
        "ldm": None, "ldm_error": disc.ldm_error, "volumes": []}
    db = disc.ldm
    if db:
        report["ldm"] = {
            "group": db.group_name, "disk": db.disk_name, "disk_guid": db.privhead.disk_guid,
            "logical_disk_start": db.privhead.logical_disk_start,
            "logical_disk_sectors": db.privhead.logical_disk_size, "config_start": db.config_start,
            "privhead_sectors": db.privhead_sectors, "notes": db.notes, "spec": db.spec(),
            "volumes": [{"index": v.index, "name": v.name, "layout": v.layout, "size": v.size,
                         "extents": v.extents, "drive_hint": v.drive_hint, "error": v.error}
                        for v in db.volumes]}
    for cand in disc.candidates:
        check = None
        if cand.fs == "ntfs" and cand.extents and not cand.error:
            check = pt.backup_boot_ok(rawio.ExtentReader(reader.read, cand.extents).read, cand.size)
        report["volumes"].append({"selector": cand.selector, "kind": cand.kind, "size": cand.size,
                                  "fs": cand.fs, "description": cand.description,
                                  "layout": cand.layout, "error": cand.error, "backup_boot_ok": check,
                                  "extents": cand.extents})
    return report


def ntfs_args(report: Dict[str, Any], os_key: str) -> List[str]:
    """Return '--source X --volume Y' for every readable NTFS volume."""
    src = quote_arg(report["source"], os_key)
    return [f"--source {src} --volume {quote_arg(v['selector'], os_key)}"
            for v in report["volumes"] if v["fs"] == "ntfs" and not v["error"]]


def _check_text(value: Optional[bool]) -> str:
    """Render a backup boot sector check."""
    return {True: "backup boot sector OK",
            False: "backup boot sector MISMATCH (extent map wrong or source truncated?)",
            None: ""}[value]


def print_report(report: Dict[str, Any], os_key: str, out: Any) -> None:
    """Print the human-readable probe report."""
    kind = "device" if report["device"] else "image"
    out.write(f"source: {report['source']} ({kind}), size {pt.human_size(report['size'])}"
              f" ({report['size'] if report['size'] is not None else 'unknown'} bytes), "
              f"sector {report['sector_size']}\n")
    table = {"gpt": "GPT" + (" (protective MBR)" if report["protective_mbr"] else ""),
             "mbr": "MBR", "none": "none (volume image or unpartitioned)"}[report["table"]]
    out.write(f"partition table: {table}\n")
    for p in report["partitions"]:
        name = f"  '{p['name']}'" if p["name"] else ""
        out.write(f"  p{p['number']:<3} start {p['start']:>12}  sectors {p['sectors']:>12}  "
                  f"{pt.human_size(p['size']):>10}  {p['type_name']:<28} fs={p['fs'] or '-'}{name}\n")
    for note in report["notes"]:
        out.write(f"  note: {note}\n")
    db = report["ldm"]
    if report["ldm_error"]:
        out.write(f"dynamic disk: LDM database unreadable: {report['ldm_error']}\n")
    if db:
        out.write(f"dynamic disk (LDM): group {db['group'] or '?'}, this disk {db['disk'] or '?'}, "
                  f"logical_disk_start {db['logical_disk_start']}, PRIVHEAD at sectors "
                  f"{', '.join(str(s) for s in db['privhead_sectors'])}\n")
        for v in db["volumes"]:
            extra = f"  ERROR: {v['error']}" if v["error"] else f"  {len(v['extents'])} extent(s)"
            out.write(f"  ldm:{v['index']} {v['name']:<14} {v['layout']:<9} {pt.human_size(v['size']):>10}"
                      f"{extra}\n")
        for note in db["notes"]:
            out.write(f"  note: {note}\n")
    out.write("volumes:\n")
    for v in report["volumes"]:
        status = v["error"] or _check_text(v["backup_boot_ok"])
        out.write(f"  --volume {v['selector']:<16} {pt.human_size(v['size']):>10}  fs={v['fs'] or '-':<9} "
                  f"{v['description']}{'  ' + status if status else ''}\n")
    args = ntfs_args(report, os_key)
    if args:
        out.write("NTFS volumes, pass to ntfs_tool.py:\n")
        for line in args:
            out.write(f"  {line}\n")
    else:
        out.write("no readable NTFS volume (FAT/exFAT: mount it read-only and use inventory_walk.py)\n")


def build_parser() -> argparse.ArgumentParser:
    """Return the argument parser."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0], epilog=EPILOG,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("source", nargs="?", help="raw device or image (/dev/rdisk4, /dev/sdb, "
                                              "\\\\.\\PhysicalDrive2, disk.img)")
    ap.add_argument("--list", action="store_true", help="list attached disks and their raw device paths")
    ap.add_argument("--all", action="store_true", help="with --list on macOS: include internal disks")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--ldmcat-spec", action="store_true",
                    help="print only the ldmcat SPEC (sectors relative to logical_disk_start)")
    ap.add_argument("--ldmcat-base", action="store_true",
                    help="print only logical_disk_start in 512-byte sectors (ldmcat -b)")
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    """CLI entry point."""
    args = build_parser().parse_args(argv)
    os_key = deps.os_key()
    if args.list:
        try:
            rows = list_disks(os_key, args.all)
        except (OSError, subprocess.CalledProcessError, ValueError) as exc:
            print(f"error: could not list disks: {exc}", file=sys.stderr)
            return 1
        if args.json:
            json.dump(rows, sys.stdout, indent=2)
            sys.stdout.write("\n")
        else:
            print_disks(rows, sys.stdout)
        return 0
    if not args.source:
        print("error: give a SOURCE or --list (see --help)", file=sys.stderr)
        return 2
    try:
        reader = rawio.open_raw(args.source)
    except PermissionError:
        print(f"error: {permission_hint(args.source, os_key)}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"error: cannot open {args.source}: {exc}", file=sys.stderr)
        return 1
    with reader:
        try:
            report = probe(reader)
        except PermissionError:
            print(f"error: {permission_hint(args.source, os_key)}", file=sys.stderr)
            return 1
        except (OSError, ValueError, ldm_mod.LdmError) as exc:  # damaged tables end here, not in a traceback
            print(f"error: probe failed: {exc}", file=sys.stderr)
            return 1
    if args.ldmcat_spec or args.ldmcat_base:
        if not report["ldm"] or not report["ldm"]["spec"]:
            print("error: no readable LDM volume on this source", file=sys.stderr)
            return 1
        lds = report["ldm"]["logical_disk_start"] * report["sector_size"] // 512
        print(report["ldm"]["spec"] if args.ldmcat_spec else lds)
        return 0
    if args.json:
        report["ntfs_args"] = ntfs_args(report, os_key)
        json.dump(report, sys.stdout, indent=2)
        sys.stdout.write("\n")
    else:
        print_report(report, os_key, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
