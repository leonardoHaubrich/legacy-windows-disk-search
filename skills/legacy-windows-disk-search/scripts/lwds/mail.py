"""Mail of the Windows era: store discovery, conversion to .eml, indexing and attachments.

Clients covered: Outlook (PST/OST, .msg, attachment caches), Outlook Express 5/6 (DBX),
Windows Mail and Windows Live Mail (EML folders), Thunderbird/Mozilla and Eudora (mbox).
Every source is opened read-only; outputs go to caller-chosen folders.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import mimetypes
import mmap
import os
import quopri
import re
import struct
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email import policy
from email.header import Header
from email.message import Message
from email.mime.application import MIMEApplication
from email.mime.message import MIMEMessage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.parser import BytesParser
from email.utils import formataddr, formatdate, mktime_tz, parsedate_tz
from html.parser import HTMLParser
from typing import Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Set, Tuple

from lwds import deps, textnorm, tsv

# ---------------------------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------------------------

STORE_COLUMNS = ["client", "era", "profile", "kind", "messages", "size", "deleted", "mtime_utc",
                 "path", "note"]
INDEX_COLUMNS = ["date_utc", "from", "to", "cc", "subject", "hits", "attachments", "size", "path"]
MAP_COLUMNS = ["file", "sha256", "bytes", "mail_date", "subject", "original_name", "mail_path"]
CONVERT_COLUMNS = ["source", "kind", "messages", "fragments", "errors", "outdir", "note"]

AVG_MESSAGE_BYTES = 4_000
"""Rough average used to guess message counts of binary stores from their size ('~N').

Plain-text mail of the DBX/mbox era is 2-4 KB; stores with attachments hold far fewer messages
than the guess. find --root DIR --count counts DBX and mbox messages exactly; convert always does."""
ESTIMATE_NOTE = ("~N = rough guess from the file size; find --root COPIES --count or convert "
                 "gives the real count")

DBX_INDEX_NAMES = {"folders.dbx", "offline.dbx", "pop3uidl.dbx", "cleanup.log"}
MOZILLA_DIRS = {"thunderbird", "mozilla", "seamonkey", "netscape"}
MOZILLA_MAIL_DIRS = {"mail", "imapmail", "local folders"}
MOZILLA_SKIP_EXT = {".msf", ".dat", ".html", ".htm", ".json", ".js", ".sqlite", ".txt", ".rdf",
                    ".mab", ".log", ".bak", ".xml", ".ini", ".sbd"}
_OLK_DIR = re.compile(r"^olk[0-9a-f]{0,6}$")
_CLIENT_ORDER = ["Outlook", "Outlook Express", "Windows Live Mail", "Windows Mail", "Thunderbird",
                 "Eudora", "EML files", "mbox", "IncrediMail", "Lotus Notes"]


@dataclass
class Store:
    """One mail store (a file, or a folder of message files) found on the disk."""

    client: str
    era: str
    profile: str
    kind: str
    path: str
    messages: str = ""
    size: int = 0
    deleted: int = 0
    mtime_utc: str = ""
    note: str = ""

    def row(self) -> List[object]:
        """Return the TSV row in STORE_COLUMNS order."""
        return [self.client, self.era, self.profile, self.kind, self.messages, self.size,
                self.deleted, self.mtime_utc, self.path, self.note]


@dataclass(frozen=True)
class FileEntry:
    """A file seen in an inventory or a directory walk."""

    path: str
    size: int = 0
    mtime_utc: str = ""
    deleted: bool = False


@dataclass(frozen=True)
class Kind:
    """Classification of one path: client, era, store kind, grouping and note."""

    client: str
    era: str
    kind: str
    per_folder: bool = False
    note: str = ""


def profile_layout(path: str) -> str:
    """Return the Windows profile layout a path belongs to (XP vs Vista+ vs 9x), or ''."""
    low = "/" + path.replace("\\", "/").lower().lstrip("/")
    if "/documents and settings/" in low:
        return "Windows 2000/XP"
    if "/winnt/profiles/" in low:
        return "Windows NT 4"
    if "/windows/application data/" in low or "/windows/profiles/" in low:
        return "Windows 9x/ME"
    if low.startswith("/users/") or "/appdata/" in low:
        return "Windows Vista/7+"
    return ""


def _in_attachment_cache(dirs: Sequence[str]) -> bool:
    """True when a path lies in an Outlook attachment cache (Content.Outlook or OLKxxxx)."""
    return "content.outlook" in dirs or any(_OLK_DIR.match(d) for d in dirs)


def classify(path: str, siblings: Optional[Set[str]] = None) -> Optional[Kind]:
    """Classify a file path as a mail store member, or return None.

    Args:
        path: Volume-rooted path with '/' or '\\' separators (any case).
        siblings: Lowercased paths of the '.msf' files seen (Thunderbird folder indexes).

    Returns:
        A Kind, or None when the path is not mail related.
    """
    norm = path.replace("\\", "/")
    low = norm.lower()
    parts = [p for p in low.split("/") if p]
    if not parts:
        return None
    name, dirs = parts[-1], parts[:-1]
    ext = os.path.splitext(name)[1]
    cache = _in_attachment_cache(dirs)
    if ext == ".dbx":
        if name in DBX_INDEX_NAMES:
            return Kind("Outlook Express", "OE 5/6, 1999-2006", "dbx-index",
                        note="folder list or POP3 state, no messages")
        return Kind("Outlook Express", "OE 5/6, 1999-2006", "dbx")
    if ext in (".pst", ".ost"):
        note = ("offline cache of an Exchange/IMAP mailbox" if ext == ".ost"
                else "personal folders file")
        return Kind("Outlook", "Outlook 97-2016", ext[1:], note=note)
    if ext == ".mbx":
        if "outlook express" in dirs:
            return Kind("Outlook Express", "OE 4, 1997-1999", "oe4-mbx",
                        note="binary OE4 store: not converted by this tool")
        return Kind("Eudora", "Eudora 1-7, 1990s-2006", "mbox",
                    note="attachments live in the Eudora 'Attach' folder, not in the mailbox")
    if ext in (".eml", ".nws"):
        if "windows live mail" in low:
            return Kind("Windows Live Mail", "WLM 2009-2012", "eml", per_folder=True)
        if "/microsoft/windows mail/" in low:
            return Kind("Windows Mail", "Vista, 2007-2009", "eml", per_folder=True)
        if cache:
            return Kind("Outlook", "Outlook 97-2016", "eml", per_folder=True,
                        note="message opened from an attachment (cache)")
        return Kind("EML files", "", "eml", per_folder=True)
    if ext == ".msg":
        note = "opened from an attachment (cache)" if cache else "saved Outlook item"
        return Kind("Outlook", "Outlook 97-2016", "msg", per_folder=True, note=note)
    if ext in (".msmessagestore", ".edb") and ("windows live mail" in low or "windows mail" in low):
        client = "Windows Live Mail" if "windows live mail" in low else "Windows Mail"
        return Kind(client, "", "index", note="ESE index only; the messages are the .eml files")
    if cache:
        return Kind("Outlook", "Outlook 97-2016", "attachment-cache", per_folder=True,
                    note="attachments opened from mail (temp copies)")
    if ext == ".mbox":
        return Kind("mbox", "", "mbox")
    if ext in (".imm", ".iml"):
        return Kind("IncrediMail", "IncrediMail 2000-2013", "unsupported",
                    note="IncrediMail store: not converted by this tool")
    if ext == ".nsf":
        return Kind("Lotus Notes", "", "unsupported", note="Lotus Notes database: not converted")
    if "eudora" in low and "attach" in dirs:
        return Kind("Eudora", "Eudora 1-7, 1990s-2006", "attachment-folder", per_folder=True,
                    note="Eudora saved attachments here")
    if MOZILLA_DIRS & set(dirs) and MOZILLA_MAIL_DIRS & set(dirs) and ext not in MOZILLA_SKIP_EXT:
        has_msf = siblings is not None and (low + ".msf") in siblings
        if ext == "" or has_msf:
            note = "mbox with .msf index" if has_msf else "mbox (no .msf seen)"
            return Kind("Thunderbird", "Thunderbird/Mozilla 2000+", "mbox", note=note)
    return None


def _estimate(kind: str, size: int) -> str:
    """Return the message estimate shown for a single-file store."""
    if kind in ("dbx-index", "index", "unsupported"):
        return "0" if kind != "unsupported" else ""
    return f"~{max(1, size // AVG_MESSAGE_BYTES)}" if size else "0"


def discover(entries: Iterable[FileEntry]) -> List[Store]:
    """Group mail-related files into stores.

    Args:
        entries: Files from an inventory or a directory walk.

    Returns:
        Stores sorted by client then path; folder stores carry exact file counts.
    """
    stores: List[Store] = []
    folders: Dict[Tuple[str, str, str], Store] = {}
    msf: Set[str] = set()
    deferred: List[FileEntry] = []
    for entry in entries:
        low = entry.path.replace("\\", "/").lower()
        if low.endswith(".msf"):
            msf.add(low)
        if any(d in low for d in MOZILLA_DIRS):
            deferred.append(entry)  # Thunderbird files are decided once every .msf is known
            continue
        kind = classify(entry.path)
        if kind is not None:
            _add_store(entry, kind, stores, folders)
    for entry in deferred:
        kind = classify(entry.path, msf)
        if kind is not None:
            _add_store(entry, kind, stores, folders)
    stores.extend(folders.values())
    order = {name: i for i, name in enumerate(_CLIENT_ORDER)}
    stores.sort(key=lambda s: (order.get(s.client, 99), s.path.lower()))
    return stores


def _add_store(entry: FileEntry, kind: Kind, stores: List[Store],
               folders: Dict[Tuple[str, str, str], Store]) -> None:
    """Add a file to its own store or to its folder store."""
    profile = profile_layout(entry.path)
    if not kind.per_folder:
        stores.append(Store(kind.client, kind.era, profile, kind.kind, entry.path,
                            _estimate(kind.kind, entry.size), entry.size, int(entry.deleted),
                            entry.mtime_utc, kind.note))
        return
    folder = entry.path.replace("\\", "/").rsplit("/", 1)[0] or "/"
    key = (kind.client, kind.kind, folder.lower())
    store = folders.get(key)
    if store is None:
        store = folders[key] = Store(kind.client, kind.era, profile, kind.kind, folder, "0",
                                     note=kind.note)
    store.messages = str(int(store.messages) + 1)
    store.size += entry.size
    store.deleted += int(entry.deleted)
    store.mtime_utc = max(store.mtime_utc, entry.mtime_utc)


def entries_from_inventory(rows: Iterable[Sequence[str]]) -> Iterator[FileEntry]:
    """Turn inventory rows (state, kind, size, mtime, ctime, ref, path) into file entries."""
    for row in rows:
        if len(row) < 7 or row[1] != "f":
            continue
        try:
            size = int(row[2] or 0)
        except ValueError:
            size = 0
        yield FileEntry(row[6], size, row[3], row[0] == "del")


def entries_from_root(root: str) -> Iterator[FileEntry]:
    """Walk a folder and yield entries with paths rooted at it ('/sub/file')."""
    root = os.path.abspath(root)
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            full = os.path.join(dirpath, name)
            try:
                st = os.stat(full)
            except OSError:
                continue
            rel = "/" + os.path.relpath(full, root).replace(os.sep, "/")
            mtime = datetime.fromtimestamp(st.st_mtime, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            yield FileEntry(rel, st.st_size, mtime, False)


def format_table(stores: Sequence[Store]) -> str:
    """Return a human readable table of stores; each store's note follows its path in '(...)'."""
    if not stores:
        return "No mail stores found.\n"
    head = ("CLIENT", "KIND", "MESSAGES", "SIZE", "DEL", "PROFILE", "PATH (NOTE)")
    rows = [(s.client, s.kind, s.messages, _human(s.size), str(s.deleted) if s.deleted else "",
             s.profile, s.path + (f"  ({s.note})" if s.note else "")) for s in stores]
    widths = [max(len(r[i]) for r in rows + [head]) for i in range(len(head) - 1)]
    lines = []
    for r in [head] + rows:
        lines.append("  ".join(c.ljust(w) for c, w in zip(r, widths)) + "  " + r[-1])
    if any(s.messages.startswith("~") for s in stores):
        lines.append(ESTIMATE_NOTE)
    return "\n".join(lines) + "\n"


def count_messages(path: str, kind: str) -> Optional[int]:
    """Return the exact message count of a DBX or mbox store file, or None (other kinds, unreadable).

    DBX counts chains that start with a header (fragments of deleted mail are not counted).
    """
    try:
        with open(path, "rb") as fh:
            if kind == "mbox":
                return sum(1 for _ in iter_mbox(fh))
            if kind != "dbx":
                return None
            head = fh.read(8)
            if head[4:8] == DBX_CLASS_FOLDERS or os.fstat(fh.fileno()).st_size <= DBX_HEADER_SIZE:
                return 0
            with mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as buf:
                return sum(1 for _off, _data, is_msg in dbx_messages(buf) if is_msg)
    except (OSError, ValueError):
        return None


def count_exact(stores: Sequence[Store], root: str) -> int:
    """Replace '~N' guesses of DBX and mbox stores under root by exact counts; return how many."""
    done = 0
    for store in stores:
        if not store.messages.startswith("~"):
            continue
        count = count_messages(os.path.join(root, store.path.lstrip("/\\")), store.kind)
        if count is not None:
            store.messages = str(count)
            done += 1
    return done


def _human(size: int) -> str:
    """Return a short human size string."""
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return str(size)  # pragma: no cover


# ---------------------------------------------------------------------------------------------
# Conversion: shared
# ---------------------------------------------------------------------------------------------

@dataclass
class ConvertResult:
    """Outcome of converting one store."""

    source: str
    kind: str
    messages: int = 0
    fragments: int = 0
    errors: int = 0
    outdir: str = ""
    note: str = ""

    def row(self) -> List[object]:
        """Return the TSV row in CONVERT_COLUMNS order."""
        return [self.source, self.kind, self.messages, self.fragments, self.errors, self.outdir,
                self.note]


class MissingToolError(RuntimeError):
    """Raised when a store needs an external tool that is not installed."""


DBX_MAGIC = b"\xcf\xad\x12\xfe"
DBX_CLASS_MESSAGES = b"\xc5\xfd\x74\x6f"
DBX_CLASS_FOLDERS = b"\xc6\xfd\x74\x6f"
PST_MAGIC = b"!BDN"
OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
DONE_MARKER = ".lwds-done"
MAIL_EXTS = (".eml", ".nws", ".msg")


def _read_head(path: str, size: int = 4096) -> bytes:
    """Return the first bytes of a file (read-only)."""
    with open(path, "rb") as fh:
        return fh.read(size)


def sniff_kind(path: str) -> Optional[str]:
    """Return the store kind of a local file from its content and name, or None.

    Kinds: dbx, dbx-folders, pst, msg, mbox, eml, unsupported.
    """
    try:
        head = _read_head(path)
    except OSError:
        return None
    ext = os.path.splitext(path)[1].lower()
    if head.startswith(DBX_MAGIC):
        return "dbx-folders" if head[4:8] == DBX_CLASS_FOLDERS else "dbx"
    if head.startswith(PST_MAGIC):
        return "pst"
    if head.startswith(OLE_MAGIC):
        return "msg" if ext == ".msg" or ext == "" else None
    if _MBOX_FIRST.match(head.lstrip(b"\r\n")):
        return "mbox"
    # Damaged signature: trust the name and let the converter (or readpst) report.
    if ext == ".dbx":
        return "dbx"
    if ext in (".pst", ".ost"):
        return "pst"
    if ext in (".eml", ".nws"):
        return "eml"
    if ext in (".mbx", ".imm", ".nsf"):
        return "unsupported"
    return None


def store_outdir(outroot: str, source: str) -> str:
    """Return a stable per-source output folder name (stem + short hash of the source path)."""
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.basename(source)) or "store"
    if textnorm.windows_reserved(stem):
        stem = "_" + stem  # 'CON.msg-<hash>' would open a device on Windows
    digest = hashlib.sha1(os.path.abspath(source).encode("utf-8", "surrogateescape")).hexdigest()
    return os.path.join(outroot, f"{stem}-{digest[:8]}")


def _write_file(path: str, data: bytes) -> None:
    """Write data atomically (temp file + rename)."""
    tmp = path + ".part"
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


def mark_done(outdir: str, result: ConvertResult) -> None:
    """Record a finished conversion so reruns skip it."""
    _write_file(os.path.join(outdir, DONE_MARKER), tsv.format_row(result.row()).encode("utf-8"))


def read_done(outdir: str) -> Optional[ConvertResult]:
    """Return the recorded result of a finished conversion, or None."""
    marker = os.path.join(outdir, DONE_MARKER)
    if not os.path.isfile(marker):
        return None
    with tsv.open_text(marker) as fh:
        rows = list(tsv.read_rows(fh))
    if not rows or len(rows[0]) < 7:
        return None
    r = rows[0]
    return ConvertResult(r[0], r[1], int(r[2] or 0), int(r[3] or 0), int(r[4] or 0), r[5],
                         "already converted; " + r[6])


# ---------------------------------------------------------------------------------------------
# DBX (Outlook Express 5/6)
# ---------------------------------------------------------------------------------------------

DBX_HEADER_SIZE = 0x24BC
"""OE 5/6 file header size; chunks are still accepted anywhere their self-offset checks out."""
DBX_MIN_OFFSET = 16
DBX_BLOCK_HEAD = 16
DBX_BLOCK_DATA = 0x200
_HEADER_LINE = re.compile(rb"\A(?:\r?\n)*[!-9;-~]{1,76}:[ \t]")


def looks_like_message(data: bytes) -> bool:
    """True when data starts like an RFC 822 header block."""
    return bool(_HEADER_LINE.match(data[:1024]))


def dbx_chunks(buf: "bytes | mmap.mmap") -> Dict[int, Tuple[int, int]]:
    """Find message chunks in a DBX image.

    A chunk header is 4 x uint32: its own file offset, data size (0x200), used length, next
    chunk offset (0 = last). The self-offset check makes false positives very unlikely.

    Returns:
        Mapping chunk offset -> (used length, next offset).
    """
    size = len(buf)
    marker = struct.pack("<I", DBX_BLOCK_DATA)
    chunks: Dict[int, Tuple[int, int]] = {}
    pos = buf.find(marker, DBX_MIN_OFFSET + 4)
    while pos != -1:
        off = pos - 4
        if off + DBX_BLOCK_HEAD <= size:
            self_off, _sz, used, nxt = struct.unpack_from("<4I", buf, off)
            used &= 0xFFFF  # tolerate stray upper bits (some format notes give a 16-bit length)
            if (self_off == off and used <= DBX_BLOCK_DATA and off + DBX_BLOCK_HEAD + used <= size
                    and (nxt == 0 or DBX_MIN_OFFSET <= nxt < size)):
                chunks[off] = (used, nxt)
        pos = buf.find(marker, pos + 1)
    return chunks


def dbx_messages(buf: "bytes | mmap.mmap") -> Iterator[Tuple[int, bytes, bool]]:
    """Yield (head offset, message bytes, is_message) for every chunk chain in a DBX image.

    Only full chunks (used == 0x200) continue a chain: a partial chunk is the last of its
    message, so a 'next' pointer on it is stale (deleted mail whose blocks were reused) and
    its target starts a chain of its own. Heads are chunks no full chunk points to; chunks
    left over afterwards (a cycle of full chunks has no head) are walked from the lowest one.
    """
    chunks = dbx_chunks(buf)
    referenced = {nxt for used, nxt in chunks.values() if nxt in chunks and used == DBX_BLOCK_DATA}
    covered: Set[int] = set()  # only decides which leftover chunks still need a walk
    for head in sorted(off for off in chunks if off not in referenced):
        data = _dbx_chain(buf, chunks, head, covered)
        if data.strip(b"\x00 \r\n"):
            yield head, data, looks_like_message(data)
    for head in sorted(chunks):
        if head not in covered:
            data = _dbx_chain(buf, chunks, head, covered)
            if data.strip(b"\x00 \r\n"):
                yield head, data, looks_like_message(data)


def _dbx_chain(buf: "bytes | mmap.mmap", chunks: Dict[int, Tuple[int, int]], head: int,
               covered: Set[int]) -> bytes:
    """Return the bytes of the chain starting at head and add its chunks to covered.

    Each chain keeps its own seen set: a stale link may share chunks with a live mail.
    """
    parts: List[bytes] = []
    seen: Set[int] = set()
    off = head
    while off in chunks and off not in seen:
        seen.add(off)
        used, nxt = chunks[off]
        parts.append(_chunk_data(buf, off, used))
        if used < DBX_BLOCK_DATA:
            break
        off = nxt
    covered |= seen
    return b"".join(parts)


def _chunk_data(buf: "bytes | mmap.mmap", off: int, used: int) -> bytes:
    """Return the used payload bytes of the chunk at off."""
    start = off + DBX_BLOCK_HEAD
    return bytes(buf[start:start + used])


def fragment_eml(source: str, offset: int, data: bytes) -> bytes:
    """Wrap a headerless DBX chain in a one-header .eml so index and show read it as body text."""
    name = re.sub(r"[\x00-\x1f]+", " ", os.path.basename(source))
    head = f"Subject: [DBX fragment at 0x{offset:X} of {name}]\r\nX-LWDS-Fragment: yes\r\n\r\n"
    return head.encode("utf-8") + data


def convert_dbx(path: str, outdir: str, keep_fragments: bool = True) -> ConvertResult:
    """Recover every message of an Outlook Express .dbx file into numbered .eml files.

    Works on damaged files and often recovers deleted messages whose blocks were not reused.
    Chains that do not start with a header (tails of deleted mail) are written as
    'fragments/NNNNNN.eml' so they get indexed; keep_fragments=False only counts them.
    """
    result = ConvertResult(path, "dbx", outdir=outdir)
    with open(path, "rb") as fh:
        head = fh.read(8)
        if head[4:8] == DBX_CLASS_FOLDERS:
            result.kind, result.note = "dbx-folders", "folder list (Folders.dbx): no messages"
            return result
        if os.fstat(fh.fileno()).st_size <= DBX_HEADER_SIZE:
            result.note = "file too small: no messages"
            return result
        os.makedirs(outdir, exist_ok=True)
        with mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as buf:
            for off, data, is_msg in dbx_messages(buf):
                if is_msg:
                    result.messages += 1
                    _write_file(os.path.join(outdir, f"{result.messages:06d}.eml"), data)
                else:
                    result.fragments += 1
                    if keep_fragments:
                        frag_dir = os.path.join(outdir, "fragments")
                        os.makedirs(frag_dir, exist_ok=True)
                        _write_file(os.path.join(frag_dir, f"{result.fragments:06d}.eml"),
                                    fragment_eml(path, off, data))
    notes = [] if head.startswith(DBX_MAGIC) else ["no DBX signature; chunks recovered by scan"]
    if result.fragments:
        notes.append(f"{result.fragments} headerless fragments " +
                     ("written to fragments/" if keep_fragments else
                      "not written (--skip-fragments)"))
    result.note = "; ".join(notes)
    return result


# ---------------------------------------------------------------------------------------------
# mbox (Thunderbird, Mozilla, Eudora)
# ---------------------------------------------------------------------------------------------

_DAYS = rb"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)"
_MONTHS = rb"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
_FROM_STRICT = re.compile(
    rb"^From \S+ +(?:" + _DAYS + rb" +" + _MONTHS + rb" +\d{1,2} +\d{1,2}:\d{2}"
    rb"|(?:" + _DAYS + rb",? +)?\d{1,2} +" + _MONTHS + rb" +\d{2,4} +\d{1,2}:\d{2})")
_MBOX_FIRST = re.compile(rb"From \S+")
_ESCAPED_FROM = re.compile(rb"^>+From ")
_MOZ_STATUS = re.compile(rb"^X-Mozilla-Status: *([0-9A-Fa-f]{1,4})", re.MULTILINE)


def iter_mbox(lines: Iterable[bytes]) -> Iterator[bytes]:
    """Split an mbox stream into messages, removing one '>' from '>From ' lines (mboxrd).

    Separators are 'From ' lines with an asctime or RFC 822 date, after a blank line or followed
    by a header line (Eudora does not always leave a blank line, and never escapes body lines).
    When the first separator has no date (loose writers), any 'From ' line after a blank line
    separates.
    """
    current: List[bytes] = []
    started = loose = False
    prev_blank = True
    pending: Optional[bytes] = None  # dated 'From ' line inside text, decided by the next line
    for line in lines:
        if pending is not None:
            if _HEADER_LINE.match(line):
                yield _finish_mbox(current)
                current = []
            else:
                current.append(pending)
            pending, prev_blank = None, False
        is_from = line.startswith(b"From ")
        if is_from and not started and not _FROM_STRICT.match(line):
            loose = True
        strict = is_from and bool(_FROM_STRICT.match(line))
        if is_from and ((strict and (prev_blank or not started)) or (loose and prev_blank)):
            if started:
                yield _finish_mbox(current)
            current, started, prev_blank = [], True, False
            continue
        if strict:
            pending = line
            continue
        if not started:
            if not line.strip():
                continue
            started = True
        if _ESCAPED_FROM.match(line):
            line = line[1:]
        current.append(line)
        prev_blank = not line.strip()
    if pending is not None:
        current.append(pending)
    if started and current:
        yield _finish_mbox(current)


def _finish_mbox(lines: List[bytes]) -> bytes:
    """Join message lines and drop the blank separator line at the end."""
    if lines and not lines[-1].strip():
        lines = lines[:-1]
    return b"".join(lines)


def is_expunged(message: bytes) -> bool:
    """True when a Thunderbird message is flagged deleted (X-Mozilla-Status bit 0x0008)."""
    header = message.split(b"\n\n", 1)[0].split(b"\r\n\r\n", 1)[0]
    m = _MOZ_STATUS.search(header)
    return bool(m and int(m.group(1), 16) & 0x0008)


def convert_mbox(path: str, outdir: str) -> ConvertResult:
    """Split an mbox file (Thunderbird no-extension file, Eudora .mbx) into .eml files."""
    result = ConvertResult(path, "mbox", outdir=outdir)
    os.makedirs(outdir, exist_ok=True)
    expunged = 0
    with open(path, "rb") as fh:
        for data in iter_mbox(fh):
            result.messages += 1
            expunged += is_expunged(data)
            _write_file(os.path.join(outdir, f"{result.messages:06d}.eml"), data)
    if expunged:
        result.note = f"{expunged} deleted-but-not-compacted messages recovered (X-Mozilla-Status)"
    return result


# ---------------------------------------------------------------------------------------------
# PST / OST (external tools)
# ---------------------------------------------------------------------------------------------

Runner = Callable[..., "subprocess.CompletedProcess[bytes]"]


def _count_files(root: str, exts: Tuple[str, ...]) -> int:
    """Count files under root with one of exts (case-insensitive)."""
    return sum(1 for _d, _s, files in os.walk(root) for f in files if f.lower().endswith(exts))


def convert_pst(path: str, outdir: str, runner: Optional[Runner] = None) -> ConvertResult:
    """Convert a PST/OST with readpst (preferred) or pffexport into .eml files.

    Args:
        path: The PST/OST file (read only by the external tool).
        outdir: Output folder.
        runner: subprocess.run stand-in (tests); None = subprocess.run.

    Raises:
        MissingToolError: When neither tool is installed (message carries the install hint).
    """
    result = ConvertResult(path, "pst", outdir=outdir)
    readpst = deps.which("readpst")
    pffexport = deps.which("pffexport")
    if not readpst and not pffexport:
        raise MissingToolError(deps.install_hint("readpst") + "  (or " +
                               deps.install_hint("pffexport") + ")")
    run = runner or subprocess.run
    os.makedirs(outdir, exist_ok=True)
    if readpst:
        # -D deleted items too, -e one .eml per message, -8 UTF-8 bodies, -q quiet.
        # No -b: it drops RTF bodies, which may be the only body of an item.
        cmd = [readpst, "-D", "-e", "-8", "-q", "-o", outdir, path]
        proc = run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        result.messages = _count_files(outdir, (".eml",))
        result.note = "readpst -D -e -8"
    else:
        target = os.path.join(outdir, "pff")
        cmd = [pffexport, "-m", "all", "-f", "all", "-q", "-t", target, path]  # type: ignore[list-item]
        proc = run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        result.messages, result.errors = assemble_pffexport(outdir, outdir)
        result.note = "pffexport -m all (incl. recovered items)"
    if proc.returncode != 0:
        err = (proc.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        result.errors += 1
        result.note += f"; exit {proc.returncode}: {err[-1] if err else ''}"
    return result


def assemble_pffexport(export_root: str, outdir: str) -> Tuple[int, int]:
    """Build .eml files from pffexport message folders (InternetHeaders + Message.* + Attachments).

    Returns:
        (messages written, folders that failed).
    """
    written: Set[str] = set()
    errors = 0
    for dirpath, dirnames, files in os.walk(export_root):
        names = {f.lower(): f for f in files}
        if not {"message.txt", "message.html", "internetheaders.txt", "outlookheaders.txt"} & set(names):
            continue
        try:
            data = _pff_message(dirpath, names)
        except Exception:  # noqa: BLE001 - one bad folder must not stop the export
            errors += 1
            continue
        target = os.path.join(outdir, _pff_name(os.path.relpath(dirpath, export_root)))
        _write_file(target, data)
        written.add(target)
        dirnames[:] = [d for d in dirnames if d.lower() != "attachments"]
    return len(written), errors


def _pff_name(rel: str) -> str:
    """Return a unique, short .eml name for a pffexport message folder (ASCII stem + hash)."""
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", rel).strip("_")[-80:] or "message"
    digest = hashlib.sha1(rel.encode("utf-8", "surrogateescape")).hexdigest()[:10]
    return f"{stem}-{digest}.eml"


def _pff_message(folder: str, names: Dict[str, str]) -> bytes:
    """Return one .eml assembled from a pffexport message folder."""
    def read(key: str) -> bytes:
        with open(os.path.join(folder, names[key]), "rb") as fh:
            return fh.read()

    msg = MIMEMultipart("mixed")
    if "internetheaders.txt" in names:
        headers = BytesParser(policy=policy.compat32).parsebytes(read("internetheaders.txt"),
                                                                 headersonly=True)
        for key, value in headers.items():
            if not key.lower().startswith(("content-", "mime-version")):
                msg[key] = value
    if "outlookheaders.txt" in names:
        _pff_outlook_headers(decode_bytes(read("outlookheaders.txt")), msg)
    if "message.txt" in names:
        msg.attach(MIMEText(decode_bytes(read("message.txt")), "plain", "utf-8"))
    if "message.html" in names:
        msg.attach(MIMEText(decode_bytes(read("message.html")), "html", "utf-8"))
    att_dir = os.path.join(folder, "Attachments")
    if os.path.isdir(att_dir):
        for dirpath, _d, files in os.walk(att_dir):
            for name in sorted(files):
                with open(os.path.join(dirpath, name), "rb") as fh:
                    msg.attach(_attachment_part(name, fh.read()))
    return msg.as_bytes()


_PFF_LINE = re.compile(r"^([A-Za-z][A-Za-z ]+?):\s*(.*?)\s*$")


def _pff_outlook_headers(text: str, msg: Message) -> None:
    """Fill Subject/From/Date from pffexport OutlookHeaders.txt (items without Internet headers)."""
    fields = {}
    for line in text.splitlines():
        m = _PFF_LINE.match(line)
        if m and m.group(2):
            fields.setdefault(m.group(1).strip().lower(), m.group(2))
    if "Subject" not in msg and fields.get("subject"):
        msg["Subject"] = Header(fields["subject"], "utf-8")
    if "From" not in msg and (fields.get("sender name") or fields.get("sender email address")):
        msg["From"] = formataddr((fields.get("sender name", ""),
                                  fields.get("sender email address", "")), charset="utf-8")
    when = fields.get("client submit time") or fields.get("delivery time") \
        or fields.get("creation time") or ""
    stamp = re.sub(r"\.\d+", "", when).replace(" UTC", "").strip()
    if "Date" not in msg and stamp:
        try:
            parsed = datetime.strptime(stamp, "%b %d, %Y %H:%M:%S").replace(tzinfo=timezone.utc)
            msg["Date"] = formatdate(parsed.timestamp(), usegmt=True)
        except ValueError:
            pass


# ---------------------------------------------------------------------------------------------
# OLE2 / Compound File Binary reader and Outlook .msg
# ---------------------------------------------------------------------------------------------

_FREESECT, _ENDOFCHAIN, _NOSTREAM = 0xFFFFFFFF, 0xFFFFFFFE, 0xFFFFFFFF


@dataclass
class CfbEntry:
    """One directory entry of a compound file."""

    name: str
    type: int
    left: int
    right: int
    child: int
    start: int
    size: int


class CompoundFile:
    """Minimal read-only OLE2 / Compound File Binary (MS-CFB) reader."""

    def __init__(self, data: bytes) -> None:
        """Parse header, FAT, mini FAT and directory.

        Raises:
            ValueError: If data is not a compound file, or is truncated or damaged.
        """
        if not data.startswith(OLE_MAGIC) or len(data) < 512:
            raise ValueError("not an OLE2 compound file")
        self.data = data
        try:
            self._parse(data)
        except (struct.error, IndexError) as exc:
            raise ValueError(f"damaged compound file: {exc}") from exc

    def _parse(self, data: bytes) -> None:
        """Read header, FAT (via the DIFAT), directory and mini stream."""
        major = struct.unpack_from("<H", data, 0x1A)[0]
        self.sector_size = 1 << struct.unpack_from("<H", data, 0x1E)[0]
        self.mini_size = 1 << struct.unpack_from("<H", data, 0x20)[0]
        n_fat, first_dir = struct.unpack_from("<II", data, 0x2C)
        self.cutoff, first_minifat, _n_minifat, first_difat, n_difat = \
            struct.unpack_from("<IIIII", data, 0x38)
        fat_sectors = [s for s in struct.unpack_from("<109I", data, 0x4C) if s < 0xFFFFFFFA]
        sid, per = first_difat, self.sector_size // 4 - 1
        seen: Set[int] = set()
        for _ in range(min(n_difat, len(data) // self.sector_size)):
            if sid >= 0xFFFFFFFA or sid in seen:
                break
            seen.add(sid)
            vals = struct.unpack_from(f"<{per + 1}I", self._sector(sid))
            fat_sectors.extend(v for v in vals[:per] if v < 0xFFFFFFFA)
            sid = vals[per]
        fat_sectors = fat_sectors[:n_fat] if n_fat else fat_sectors
        self.fat: List[int] = []
        for s in fat_sectors:
            self.fat.extend(struct.unpack_from(f"<{self.sector_size // 4}I", self._sector(s)))
        dir_bytes = self._chain_bytes(first_dir, self.fat, self._sector)
        self.entries = [self._entry(dir_bytes[i:i + 128], major)
                        for i in range(0, len(dir_bytes) - 127, 128)]
        if not self.entries:
            raise IndexError("empty directory")
        minifat_bytes = self._chain_bytes(first_minifat, self.fat, self._sector)
        self.minifat = list(struct.unpack_from(f"<{len(minifat_bytes) // 4}I", minifat_bytes))
        root = self.entries[0]
        self.ministream = self._chain_bytes(root.start, self.fat, self._sector)[:root.size]

    def _sector(self, sid: int) -> bytes:
        """Return regular sector sid."""
        start = (sid + 1) * self.sector_size
        return self.data[start:start + self.sector_size]

    def _mini(self, sid: int) -> bytes:
        """Return mini sector sid."""
        start = sid * self.mini_size
        return self.ministream[start:start + self.mini_size]

    @staticmethod
    def _chain_bytes(start: int, table: List[int], reader: Callable[[int], bytes]) -> bytes:
        """Follow a sector chain and return the concatenated bytes (cycle-safe)."""
        out: List[bytes] = []
        sid, steps = start, 0
        while sid < len(table) and steps <= len(table):
            out.append(reader(sid))
            sid, steps = table[sid], steps + 1
        return b"".join(out)

    @staticmethod
    def _entry(raw: bytes, major: int) -> CfbEntry:
        """Decode one 128-byte directory entry."""
        name_len = struct.unpack_from("<H", raw, 64)[0]
        name = raw[:max(0, min(name_len, 64) - 2)].decode("utf-16-le", "replace")
        left, right, child = struct.unpack_from("<III", raw, 68)
        start, size = struct.unpack_from("<IQ", raw, 116)
        if major == 3:
            size &= 0xFFFFFFFF
        return CfbEntry(name, raw[66], left, right, child, start, size)

    def children(self, index: int) -> Dict[str, int]:
        """Return {name: entry index} for the direct children of a storage entry."""
        out: Dict[str, int] = {}
        stack = [self.entries[index].child]
        seen: Set[int] = set()
        while stack:
            i = stack.pop()
            if i == _NOSTREAM or i >= len(self.entries) or i in seen:
                continue
            seen.add(i)
            entry = self.entries[i]
            out[entry.name] = i
            stack.extend((entry.left, entry.right))
        return out

    def read(self, index: int) -> bytes:
        """Return the content of a stream entry."""
        entry = self.entries[index]
        if entry.size < self.cutoff:
            data = self._chain_bytes(entry.start, self.minifat, self._mini)
        else:
            data = self._chain_bytes(entry.start, self.fat, self._sector)
        return data[:entry.size]


PT_STRING8, PT_UNICODE, PT_BINARY, PT_OBJECT, PT_SYSTIME, PT_LONG = \
    0x001E, 0x001F, 0x0102, 0x000D, 0x0040, 0x0003
_SUBSTG = re.compile(r"^__substg1\.0_([0-9A-Fa-f]{4})([0-9A-Fa-f]{4})$")
_FILETIME_EPOCH = 116444736000000000


def _filetime_to_unix(value: int) -> Optional[float]:
    """Convert a Windows FILETIME (100 ns since 1601) to a POSIX timestamp."""
    if value <= _FILETIME_EPOCH:
        return None
    return (value - _FILETIME_EPOCH) / 10_000_000


def msg_properties(cf: CompoundFile, storage: int, header_size: int) -> Dict[int, object]:
    """Return {property id: value} of an .msg storage (string, bytes, int or timestamp).

    Args:
        cf: The compound file.
        storage: Index of the storage (0 for the message root).
        header_size: Size of the __properties_version1.0 header (32 top, 24 embedded, 8 others).
    """
    props: Dict[int, object] = {}
    kids = cf.children(storage)
    codepage = "cp1252"
    fixed = kids.get("__properties_version1.0")
    if fixed is not None:
        raw = cf.read(fixed)
        for off in range(header_size, len(raw) - 15, 16):
            tag, _flags, value = struct.unpack_from("<IIQ", raw, off)
            ptype, pid = tag & 0xFFFF, tag >> 16
            if ptype == PT_SYSTIME:
                props[pid] = _filetime_to_unix(value)
            elif ptype in (PT_LONG, 0x0002, 0x000B):
                props[pid] = value & 0xFFFFFFFF
        cpid = props.get(0x3FFD) or props.get(0x3FDE)
        if isinstance(cpid, int) and cpid:
            codepage = f"cp{cpid}" if cpid not in (65001, 20127, 28591) else \
                {65001: "utf-8", 20127: "ascii", 28591: "latin-1"}[cpid]
    for name, idx in kids.items():
        m = _SUBSTG.match(name)
        if not m:
            continue
        pid, ptype = int(m.group(1), 16), int(m.group(2), 16)
        if ptype == PT_OBJECT:
            props[pid] = ("storage", idx)
            continue
        if cf.entries[idx].type != 2:
            continue
        data = cf.read(idx)
        if ptype == PT_UNICODE:
            props[pid] = data.decode("utf-16-le", "replace").split("\x00", 1)[0]
        elif ptype == PT_STRING8:
            props[pid] = decode_bytes(data.split(b"\x00", 1)[0], codepage)
        elif ptype == PT_BINARY:
            props[pid] = data
    return props


def _str_prop(props: Dict[int, object], *ids: int) -> str:
    """Return the first non-empty string property among ids."""
    for pid in ids:
        value = props.get(pid)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


MAX_NESTING = 8
"""How deep embedded messages and message-like attachments are followed (loop guard)."""
NOTE_HEADER = "X-LWDS-Note"
RTF_NOTE = "compressed RTF body not decoded"


def msg_to_message(cf: CompoundFile, storage: int = 0, header_size: int = 32,
                   depth: int = 0) -> Message:
    """Build an RFC 822 message from an .msg storage (headers, bodies, recipients, attachments)."""
    props = msg_properties(cf, storage, header_size)
    msg = MIMEMultipart("mixed")
    transport = _str_prop(props, 0x007D)
    if transport:
        parsed = BytesParser(policy=policy.compat32).parsebytes(
            transport.encode("utf-8", "replace"), headersonly=True)
        for key, value in parsed.items():
            if not key.lower().startswith(("content-", "mime-version")):
                msg[key] = value
    if "Subject" not in msg:
        msg["Subject"] = Header(_str_prop(props, 0x0037, 0x0E1D), "utf-8")
    if "From" not in msg:
        sender = _str_prop(props, 0x5D01, 0x0C1F, 0x0065)
        msg["From"] = formataddr((_str_prop(props, 0x0C1A, 0x0042), sender), charset="utf-8")
    if "Date" not in msg:
        when = props.get(0x0039) or props.get(0x0E06)
        if isinstance(when, float):
            msg["Date"] = formatdate(when, usegmt=True)
    kids = cf.children(storage)
    if "To" not in msg:
        _msg_recipients(cf, kids, msg)
    body = _str_prop(props, 0x1000)
    html_body = props.get(0x1013)
    if isinstance(html_body, bytes):
        html_body = decode_bytes(html_body, None)
    if not body and not html_body and isinstance(props.get(0x1009), bytes):
        msg[NOTE_HEADER] = RTF_NOTE  # PR_RTF_COMPRESSED only: text not searched
    if body or not html_body:
        msg.attach(MIMEText(body, "plain", "utf-8"))
    if isinstance(html_body, str) and html_body.strip():
        msg.attach(MIMEText(html_body, "html", "utf-8"))
    for name in sorted(n for n in kids if n.startswith("__attach_version1.0_#")):
        part = _msg_attachment(cf, kids[name], depth)
        if part is None:
            continue
        if isinstance(part, str):
            msg[NOTE_HEADER] = part
            continue
        msg.attach(part)
    return msg


def _msg_recipients(cf: CompoundFile, kids: Dict[str, int], msg: Message) -> None:
    """Add To/Cc headers from the __recip_version1.0_# storages."""
    to: List[str] = []
    cc: List[str] = []
    for name in sorted(n for n in kids if n.startswith("__recip_version1.0_#")):
        props = msg_properties(cf, kids[name], 8)
        addr = formataddr((_str_prop(props, 0x3001), _str_prop(props, 0x39FE, 0x3003)),
                          charset="utf-8")
        (cc if props.get(0x0C15) == 2 else to).append(addr)
    if to:
        msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)


def _msg_attachment(cf: CompoundFile, storage: int, depth: int) -> "Message | str | None":
    """Return a MIME part for one .msg attachment storage (embedded messages included).

    Returns a note string instead when an embedded message is nested beyond MAX_NESTING.
    """
    props = msg_properties(cf, storage, 8)
    name = _str_prop(props, 0x3707, 0x3704, 0x3001) or "attachment.bin"
    data = props.get(0x3701)
    if isinstance(data, tuple):
        if depth >= MAX_NESTING:
            return f"embedded message '{_safe_name(name)}' nested too deep: not read"
        inner = msg_to_message(cf, data[1], 24, depth + 1)
        part = MIMEMessage(inner)
        part.add_header("Content-Disposition", "attachment",
                        filename=("utf-8", "", _safe_name(name) + ".eml"))
        return part
    if isinstance(data, bytes):
        return _attachment_part(name, data, _str_prop(props, 0x370E))
    return None


def _attachment_part(name: str, data: bytes, ctype: str = "") -> Message:
    """Return an attachment MIME part with an RFC 2231 encoded file name.

    message/* and multipart/* are never used: a reader would parse the base64 text as a
    nested message. The bytes stay intact; iter_parts unpacks .eml/.mht files for search.
    """
    ctype = (ctype or mimetypes.guess_type(name)[0] or "").strip().lower()
    if "/" not in ctype or ctype.startswith(("message/", "multipart/")):
        ctype = "application/octet-stream"
    maintype, _, subtype = ctype.partition("/")
    part = MIMEApplication(data, _subtype=subtype or "octet-stream")
    if maintype != "application":
        part.replace_header("Content-Type", ctype)
    part.add_header("Content-Disposition", "attachment", filename=("utf-8", "", name))
    return part


def msg_to_eml(data: bytes) -> bytes:
    """Convert the bytes of an Outlook .msg file into .eml bytes.

    Raises:
        ValueError: If data is not a compound file, or is damaged.
    """
    cf = CompoundFile(data)
    try:
        return msg_to_message(cf).as_bytes()
    except (struct.error, IndexError, RecursionError) as exc:
        raise ValueError(f"damaged compound file: {exc}") from exc


def convert_msg(path: str, outdir: str) -> ConvertResult:
    """Convert one .msg file into '<outdir>/<stem>-<hash>.eml'."""
    target = store_outdir(outdir, path) + ".eml"
    result = ConvertResult(path, "msg", outdir=target)
    os.makedirs(outdir, exist_ok=True)
    with open(path, "rb") as fh:
        data = fh.read()
    _write_file(target, msg_to_eml(data))
    result.messages = 1
    return result


# ---------------------------------------------------------------------------------------------
# TNEF (winmail.dat)
# ---------------------------------------------------------------------------------------------

TNEF_SIGNATURE = 0x223E9F78
ATT_ATTACH_REND_DATA = 0x00069002
ATT_ATTACH_TITLE = 0x00018010
ATT_ATTACH_DATA = 0x0006800F
ATT_ATTACHMENT = 0x00069005
LVL_ATTACHMENT = 2


def tnef_attachments(data: bytes) -> List[Tuple[str, bytes]]:
    """Return (name, bytes) for the files packed in a TNEF (winmail.dat) blob.

    Uses attAttachTitle for the name and the MAPI long file name (0x3707) when present.
    """
    if len(data) < 6 or struct.unpack_from("<I", data, 0)[0] != TNEF_SIGNATURE:
        return []
    items: List[Dict[str, object]] = []
    pos = 6
    while pos + 9 <= len(data):
        level = data[pos]
        attr, length = struct.unpack_from("<II", data, pos + 1)
        value = data[pos + 9:pos + 9 + length]
        pos += 9 + length + 2
        if level != LVL_ATTACHMENT:
            continue
        if attr == ATT_ATTACH_REND_DATA or not items:
            items.append({"name": "", "data": b""})
        if attr == ATT_ATTACH_TITLE:
            items[-1]["name"] = decode_bytes(value.split(b"\x00", 1)[0], "cp1252")
        elif attr == ATT_ATTACH_DATA:
            items[-1]["data"] = value
        elif attr == ATT_ATTACHMENT:
            long_name = _tnef_long_name(value)
            if long_name:
                items[-1]["name"] = long_name
    out = []
    for i, item in enumerate(items):
        if item["data"]:
            out.append((str(item["name"]) or f"attachment{i + 1}.bin", bytes(item["data"])))  # type: ignore[arg-type]
    return out


_TNEF_FIXED = {0x0002: 4, 0x0003: 4, 0x000B: 4, 0x0004: 4, 0x0005: 8, 0x0006: 8, 0x0007: 8,
               0x0014: 8, 0x0040: 8, 0x000A: 4}


def _tnef_long_name(blob: bytes) -> str:
    """Return PR_ATTACH_LONG_FILENAME (0x3707) from a TNEF MAPI property list, or ''."""
    try:
        count = struct.unpack_from("<I", blob, 0)[0]
        pos = 4
        for _ in range(count):
            if pos >= len(blob):
                return ""
            ptype, pid = struct.unpack_from("<HH", blob, pos)
            pos += 4
            if pid >= 0x8000:  # named property: GUID, kind, then id or name
                kind = struct.unpack_from("<I", blob, pos + 16)[0]
                pos += 20
                if kind == 0:
                    pos += 4
                else:
                    nlen = struct.unpack_from("<I", blob, pos)[0]
                    pos += 4 + nlen + (-nlen % 4)
            multi = bool(ptype & 0x1000)
            base = ptype & 0x0FFF
            nvals = 1
            if multi or base in (PT_STRING8, PT_UNICODE, PT_BINARY, PT_OBJECT):
                nvals = struct.unpack_from("<I", blob, pos)[0]
                pos += 4
            if base in _TNEF_FIXED:
                pos += _TNEF_FIXED[base] * nvals
                continue
            if base not in (PT_STRING8, PT_UNICODE, PT_BINARY, PT_OBJECT):
                return ""
            for _v in range(nvals):
                vlen = struct.unpack_from("<I", blob, pos)[0]
                value = blob[pos + 4:pos + 4 + vlen]
                pos += 4 + vlen + (-vlen % 4)
                if pid == 0x3707 and base == PT_UNICODE:
                    return value.decode("utf-16-le", "replace").rstrip("\x00")
                if pid == 0x3707 and base == PT_STRING8:
                    return decode_bytes(value.rstrip(b"\x00"), "cp1252")
    except struct.error:
        return ""
    return ""


# ---------------------------------------------------------------------------------------------
# Decoding helpers
# ---------------------------------------------------------------------------------------------

_CHARSET_ALIASES = {
    "iso-8859-1": "cp1252", "iso8859-1": "cp1252", "latin1": "cp1252", "latin-1": "cp1252",
    "us-ascii": "ascii", "ansi_x3.4-1968": "ascii", "x-user-defined": "cp1252",
    "iso-8859-8-i": "iso-8859-8", "ks_c_5601-1987": "cp949", "gb2312": "gbk",
    "x-mac-roman": "mac_roman", "macintosh": "mac_roman", "windows-874": "cp874",
    "unknown-8bit": "", "x-unknown": "", "unknown": "", "default": "", "8bit": "",
}


def _norm_charset(charset: Optional[str]) -> str:
    """Return a Python codec name for a declared MIME charset ('' when meaningless)."""
    cs = (charset or "").strip().strip('"').lower().split("*", 1)[0]
    return _CHARSET_ALIASES.get(cs, cs)


def decode_bytes(raw: bytes, charset: Optional[str] = None) -> str:
    """Decode bytes with the declared charset, then UTF-8 (when undeclared), cp1252, latin-1."""
    declared = _norm_charset(charset)
    candidates = [declared] if declared else ["utf-8"]
    for cs in candidates + ["cp1252", "latin-1"]:
        try:
            return raw.decode(cs)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("latin-1")  # pragma: no cover - latin-1 never fails


_ENCODED_WORD = re.compile(r"=\?([^?\s]+)\?([QqBb])\?([^?]*)\?=")
_EW_GAP = re.compile(r"(?<=\?=)[ \t]+(?==\?)")


def _decode_word(m: "re.Match[str]") -> str:
    """Decode one RFC 2047 encoded word; return it unchanged when broken."""
    charset, enc, payload = m.group(1), m.group(2).upper(), m.group(3)
    try:
        if enc == "B":
            raw = base64.b64decode(payload + "=" * (-len(payload) % 4))
        else:
            raw = quopri.decodestring(payload.encode("latin-1", "replace"), header=True)
    except (binascii.Error, ValueError):
        return m.group(0)
    if not raw and payload:
        return m.group(0)
    return decode_bytes(raw, charset)


def decode_header_value(value: object) -> str:
    """Decode a raw header value: 8-bit bytes, folding and RFC 2047 words in any charset."""
    if value is None:
        return ""
    if isinstance(value, Header):
        value = str(value)
    text = str(value)
    if any("\udc80" <= c <= "\udcff" for c in text):
        text = decode_bytes(text.encode("ascii", "surrogateescape"), None)
    text = re.sub(r"\r?\n[ \t]+", " ", text).replace("\r", "").replace("\n", " ")
    text = _EW_GAP.sub("", text)
    return _ENCODED_WORD.sub(_decode_word, text).strip()


class _HtmlText(HTMLParser):
    """Collect visible text of an HTML document."""

    _BLOCK = {"p", "br", "div", "tr", "li", "h1", "h2", "h3", "h4", "table", "blockquote"}
    _HEAD_ONLY = {"html", "head", "title", "meta", "link", "base", "style", "script", "noscript"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []
        self.skip = 0
        self.in_head = False

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag == "head":
            self.in_head = True
        elif tag not in self._HEAD_ONLY:
            self.in_head = False  # <body> or any body tag ends an unclosed <head>, as browsers do
        if tag in ("script", "style"):
            self.skip += 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style") and self.skip:
            self.skip -= 1
        elif tag == "head":
            self.in_head = False

    def handle_data(self, data: str) -> None:
        if not self.skip and not self.in_head:
            self.parts.append(data)


def html_to_text(markup: str) -> str:
    """Return the visible text of HTML with whitespace tidied."""
    parser = _HtmlText()
    try:
        parser.feed(markup)
        parser.close()
    except Exception:  # noqa: BLE001 - malformed HTML falls back to tag stripping
        return re.sub(r"<[^>]+>", " ", markup)
    text = "".join(parser.parts).replace("\xa0", " ")
    return re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n\n", text)).strip()


def load_message(data: bytes) -> Message:
    """Parse message bytes with policy.default, falling back to compat32 on any error."""
    try:
        msg = BytesParser(policy=policy.default).parsebytes(data)
        for part in msg.walk():
            part.get_content_type()
            part.get_filename()
            part.get_content_disposition()
        return msg
    except Exception:  # noqa: BLE001 - broken MIME is common in old mail
        return BytesParser(policy=policy.compat32).parsebytes(data)


def load_mail_file(path: str) -> bytes:
    """Return .eml bytes for a mail file; .msg (OLE2) files are converted on the fly."""
    with open(path, "rb") as fh:
        data = fh.read()
    if data.startswith(OLE_MAGIC):
        return msg_to_eml(data)
    return data


def raw_header(msg: Message, name: str) -> str:
    """Return every raw value of header name joined by ', ' (undecoded source text)."""
    lname = name.lower()
    values = [str(v) for k, v in msg.raw_items() if k.lower() == lname]
    return ", ".join(values)


def header(msg: Message, name: str) -> str:
    """Return a decoded header value."""
    return decode_header_value(raw_header(msg, name))


_RECEIVED_DATE = re.compile(r";\s*([^;]+)$")


def date_utc(msg: Message) -> str:
    """Return the message date as 'YYYY-MM-DD HH:MM:SS' UTC (Date, else last Received), or ''."""
    candidates = [header(msg, "Date")]
    received = [decode_header_value(v) for k, v in msg.raw_items() if k.lower() == "received"]
    for value in reversed(received):
        m = _RECEIVED_DATE.search(value)
        if m:
            candidates.append(m.group(1))
    for value in candidates:
        parsed = parsedate_tz(value) if value else None
        if not parsed:
            continue
        try:
            if parsed[9] is None:
                parsed = parsed[:9] + (0,)
            stamp = mktime_tz(parsed)
            return datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        except (OverflowError, ValueError, OSError):
            continue
    return ""


def _safe_name(name: str) -> str:
    """Return name without path separators and control characters."""
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    return re.sub(r"[\x00-\x1f]+", " ", name).strip() or "unnamed"


# ---------------------------------------------------------------------------------------------
# Message parts and summaries
# ---------------------------------------------------------------------------------------------

@dataclass
class MailPart:
    """A decoded leaf of a message: body text, HTML or attachment."""

    kind: str  # 'text', 'html' or 'attachment'
    name: str = ""
    data: bytes = b""
    content_type: str = ""
    text: str = ""


def _part_text(part: Message) -> str:
    """Decode a text part with its declared charset and legacy fallbacks."""
    payload = part.get_payload(decode=True)
    if not isinstance(payload, bytes):
        payload = str(part.get_payload()).encode("utf-8", "replace")
    return decode_bytes(payload, part.get_content_charset())


MESSAGE_FILE_EXTS = (".eml", ".nws", ".mht", ".mhtml")
"""Attachments with these names are parsed as mail too (forwarded .eml, saved web pages)."""


def iter_parts(msg: Message, depth: int = 0) -> Iterator[MailPart]:
    """Yield the body texts and attachments of a message, nested messages and TNEF included.

    Attached .eml/.nws/.mht files are also unpacked (up to MAX_NESTING levels): their texts
    are yielded and their attachments get names like 'forwarded.eml/contract.pdf'.
    """
    skip: Set[int] = set()  # bogus sub-parts of an encoded message/rfc822
    for part in msg.walk():
        if id(part) in skip:
            continue
        try:
            ctype = part.get_content_type()
        except Exception:  # noqa: BLE001
            ctype = "application/octet-stream"
        if part.is_multipart() and ctype != "message/rfc822":
            continue
        if ctype.startswith("multipart/"):
            # Declared multipart without a boundary line (truncated or recovered mail): text.
            yield MailPart("text", content_type="text/plain", text=_part_text(part))
            continue
        raw_name = part.get_filename()
        name = _safe_name(decode_header_value(raw_name)) if raw_name else ""
        disposition = part.get_content_disposition()
        if ctype == "message/rfc822":
            encoded = _encoded_inner(part)
            if encoded is None:
                yield _nested_part(part, name)
                continue
            # The parser read base64/QP text as a message: use the decoded bytes instead.
            skip.update(id(sub) for sub in part.walk() if sub is not part)
            name = name or "forwarded.eml"
            yield MailPart("attachment", name, encoded, ctype)
            yield from _unpack_message_file(name, encoded, depth)
            continue
        if part.get_content_maintype() == "text" and not name and disposition != "attachment":
            text = _part_text(part)
            yield MailPart("html" if ctype == "text/html" else "text", content_type=ctype,
                           text=text)
            continue
        data = part.get_payload(decode=True)
        if not isinstance(data, bytes):
            data = b""
        if not name:
            name = "unnamed" + (mimetypes.guess_extension(ctype) or ".bin")
        yield MailPart("attachment", name, data, ctype)
        if name.lower() == "winmail.dat" or ctype == "application/ms-tnef":
            for inner_name, inner in tnef_attachments(data):
                yield MailPart("attachment", f"{name}/{_safe_name(inner_name)}", inner,
                               mimetypes.guess_type(inner_name)[0] or "application/octet-stream")
        elif name.lower().endswith(MESSAGE_FILE_EXTS):
            yield from _unpack_message_file(name, data, depth)


def _unpack_message_file(name: str, data: bytes, depth: int) -> Iterator[MailPart]:
    """Yield the parts of an attached mail file; its attachments are named 'name/inner'."""
    if depth >= MAX_NESTING or not looks_like_message(data):
        return
    for sub in iter_parts(load_message(data), depth + 1):
        sub.name = f"{name}/{sub.name}" if sub.kind == "attachment" else sub.name or name
        yield sub


def _encoded_inner(part: Message) -> Optional[bytes]:
    """Return the decoded bytes of a base64/QP encoded message/rfc822 part, else None."""
    cte = str(part.get("Content-Transfer-Encoding", "")).strip().lower()
    if cte not in ("base64", "quoted-printable"):
        return None
    payload = part.get_payload()
    inner = payload[0] if isinstance(payload, list) and payload else None
    try:
        text = inner.as_bytes(policy=policy.compat32) if isinstance(inner, Message) else b""
        if cte == "quoted-printable":
            return quopri.decodestring(text.lstrip(b"\r\n"))
        clean = re.sub(rb"[^A-Za-z0-9+/]", b"", text)
        return base64.b64decode(clean + b"=" * (-len(clean) % 4))
    except (binascii.Error, ValueError, TypeError, LookupError):
        return b""


def _nested_part(part: Message, name: str) -> MailPart:
    """Return the attachment entry for an embedded message/rfc822 part."""
    payload = part.get_payload()
    inner = payload[0] if isinstance(payload, list) and payload else None
    data = b""
    if isinstance(inner, Message):
        try:
            data = inner.as_bytes(policy=policy.compat32)
        except Exception:  # noqa: BLE001
            data = b""
        if not name:
            name = _safe_name(header(inner, "Subject") or "forwarded") + ".eml"
    return MailPart("attachment", name or "forwarded.eml", data, "message/rfc822")


@dataclass
class MailSummary:
    """Decoded view of one message used by index and show."""

    date_utc: str
    sender: str
    to: str
    cc: str
    subject: str
    text: str
    attachments: List[Tuple[str, int]] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    def search_text(self) -> str:
        """Return everything a term may match: addresses, subject, body and attachment names."""
        names = " ".join(n for n, _s in self.attachments)
        return "\n".join([self.sender, self.to, self.cc, self.subject, self.text, names])


_WORD = re.compile(r"\w+")


def _words(text: str) -> Set[str]:
    """Return the folded words of a text."""
    return set(_WORD.findall(textnorm.fold(text)))


def summarize(msg: Message) -> MailSummary:
    """Return headers, readable body and attachment list.

    The body is the plain text; HTML text is added when it carries words the plain text
    lacks (stub text parts, different HTML parts), so it is both shown and searched.
    """
    texts: List[str] = []
    htmls: List[str] = []
    atts: List[Tuple[str, int]] = []
    for part in iter_parts(msg):
        label = f"[inside {part.name}]\n" if part.name else ""  # text of an attached .eml
        if part.kind == "text":
            texts.append(label + part.text if part.text.strip() else "")
        elif part.kind == "html":
            htmls.append(label + html_to_text(part.text))
        else:
            atts.append((part.name, len(part.data)))
    body = "\n\n".join(t for t in texts if t.strip())
    if not body:
        body = "\n\n".join(h for h in htmls if h.strip())
    else:
        known = _words(body)
        extra = [h for h in htmls if _words(h) - known]
        if extra:
            body += "\n\n[HTML part]\n" + "\n\n".join(extra)
    notes: List[str] = []
    for part in msg.walk():  # notes of embedded messages count too
        for key, value in part.raw_items():
            note = decode_header_value(value) if key.lower() == NOTE_HEADER.lower() else ""
            if note and note not in notes:
                notes.append(note)
    return MailSummary(date_utc(msg), header(msg, "From"), header(msg, "To"), header(msg, "Cc"),
                       header(msg, "Subject"), body, atts, notes)


def format_attachments(atts: Sequence[Tuple[str, int]], notes: Sequence[str] = ()) -> str:
    """Return 'name (bytes) | name (bytes)', then any '[note]' about unsearched content."""
    return " | ".join([f"{name} ({size})" for name, size in atts] + [f"[{n}]" for n in notes])


# ---------------------------------------------------------------------------------------------
# Index
# ---------------------------------------------------------------------------------------------

@dataclass
class Matcher:
    """Per-term regexes over prepared (folded) text."""

    labels: List[str]
    patterns: List["re.Pattern[str]"]

    def hits(self, text: str) -> List[str]:
        """Return labels of every term found in text."""
        prepared = textnorm.prepare(text)
        return [lab for lab, pat in zip(self.labels, self.patterns) if pat.search(prepared)]


def build_matcher(terms: Sequence[str], fuzzy: bool = False) -> Optional[Matcher]:
    """Compile one regex per term (textnorm rules); None when there are no terms."""
    labels = [t.strip() for t in terms if t.strip()]
    if not labels:
        return None
    return Matcher(labels, [re.compile(textnorm.term_regex(t, fuzzy)) for t in labels])


def index_row(path: str, matcher: Optional[Matcher]) -> List[object]:
    """Return the mail-index row for one file; errors become a row, never an exception."""
    try:
        size = os.path.getsize(path)
    except OSError:
        size = 0
    try:
        summary = summarize(load_message(load_mail_file(path)))
    except Exception as exc:  # noqa: BLE001 - errors are data in the index
        return ["", "", "", "", f"ERROR: {type(exc).__name__}: {exc}", "", "", size, path]
    hits = ",".join(matcher.hits(summary.search_text())) if matcher is not None else ""
    return [summary.date_utc, summary.sender, summary.to, summary.cc, summary.subject, hits,
            format_attachments(summary.attachments, summary.notes), size, path]


def iter_mail_files(roots: Sequence[str], exts: Tuple[str, ...] = MAIL_EXTS) -> Iterator[str]:
    """Yield mail files under roots (files are yielded as given), sorted per folder."""
    for root in roots:
        if os.path.isfile(root):
            yield root
            continue
        for dirpath, dirnames, files in os.walk(root):
            dirnames.sort()
            for name in sorted(files):
                if name.lower().endswith(exts):
                    yield os.path.join(dirpath, name)


def done_paths(out_path: str, column: int) -> Set[str]:
    """Return the values of a column in an existing TSV output (for resuming)."""
    if not os.path.isfile(out_path):
        return set()
    with tsv.open_text(out_path) as fh:
        return {row[column] for row in tsv.read_rows(fh) if len(row) > column}


_WORKER_MATCHER: Optional[Matcher] = None


def init_worker(terms: Sequence[str], fuzzy: bool) -> None:
    """Process pool initializer: compile the matcher once per worker."""
    global _WORKER_MATCHER
    _WORKER_MATCHER = build_matcher(terms, fuzzy)


def index_worker(path: str) -> List[object]:
    """Process pool task."""
    return index_row(path, _WORKER_MATCHER)


# ---------------------------------------------------------------------------------------------
# Attachments
# ---------------------------------------------------------------------------------------------

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tif", ".tiff", ".wmf", ".emf"}
SCAN_EXTS = {".tif", ".tiff"}
"""Scanner and fax output: never skipped as a small image (a 1-bit page can be 30 KB)."""
MIN_IMAGE_BYTES = 10_000
"""Default size under which an image attachment counts as a logo or signature icon."""


@dataclass
class AttachmentStats:
    """Counters of an attachment extraction run (every cap is reported)."""

    mails: int = 0
    skipped_mails: int = 0
    attachments: int = 0
    written: int = 0
    duplicates: int = 0
    small_images: int = 0
    other_ext: int = 0
    errors: int = 0
    skipped_images: Dict[str, Tuple[str, int]] = field(default_factory=dict)
    """sha256 -> (original name, bytes) of every distinct small image skipped."""


def attachment_ext(name: str, content_type: str) -> str:
    """Return a safe lowercase extension from the name, else from the content type, else .bin."""
    ext = os.path.splitext(name)[1].lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,10}", ext):
        ext = mimetypes.guess_extension(content_type or "") or ".bin"
    return ext


def utc_timestamp(when: str) -> Optional[float]:
    """Return a 'YYYY-MM-DD HH:MM:SS' UTC string as a POSIX timestamp, or None when unparseable."""
    try:
        return datetime.strptime(when, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    except (ValueError, OverflowError):
        return None


def date_file(path: str, stamp: Optional[float]) -> None:
    """Set path's mtime to stamp when stamp is earlier, so a shared attachment keeps its first mail's date."""
    if stamp is None:
        return
    try:
        if stamp < os.stat(path).st_mtime:
            os.utime(path, (stamp, stamp))
    except (OSError, OverflowError, ValueError):
        pass  # a date the filesystem cannot store leaves the extraction time


def extract_from_mail(path: str, outdir: str, seen: Set[str], stats: AttachmentStats,
                      exts: Optional[Set[str]], min_image_bytes: int) -> List[List[object]]:
    """Extract one mail's attachments into outdir; return attachment-map rows.

    Each saved file's mtime is the date of the earliest mail it came from (the extraction time
    when no mail has a date). TIFF images are never skipped as small.
    """
    msg = load_message(load_mail_file(path))
    when, subject = date_utc(msg), header(msg, "Subject")
    stamp = utc_timestamp(when)
    rows: List[List[object]] = []
    for part in iter_parts(msg):
        if part.kind != "attachment":
            continue
        stats.attachments += 1
        ext = attachment_ext(part.name, part.content_type)
        if exts is not None and ext.lstrip(".") not in exts:
            stats.other_ext += 1
            continue
        is_image = ext in IMAGE_EXTS or part.content_type.startswith("image/")
        digest = hashlib.sha256(part.data).hexdigest()
        if is_image and ext not in SCAN_EXTS and len(part.data) < min_image_bytes:
            stats.small_images += 1
            stats.skipped_images.setdefault(digest, (part.name or "(unnamed)", len(part.data)))
            continue
        fname = digest[:16] + ext
        target = os.path.join(outdir, fname)
        if fname in seen or os.path.exists(target):
            stats.duplicates += 1
        else:
            _write_file(target, part.data)
            stats.written += 1
        date_file(target, stamp)
        seen.add(fname)
        rows.append([fname, digest, len(part.data), when, subject, part.name, path])
    return rows


__all__ = [
    "AttachmentStats", "CompoundFile", "attachment_ext", "index_worker", "init_worker",
    "is_expunged", "looks_like_message", "mark_done", "read_done", "ConvertResult", "FileEntry", "Kind", "MailPart",
    "MailSummary", "Matcher", "MissingToolError", "Store", "assemble_pffexport", "build_matcher",
    "classify", "convert_dbx", "count_exact", "count_messages", "convert_mbox", "convert_msg",
    "convert_pst", "date_utc",
    "date_file", "dbx_chunks", "dbx_messages", "decode_bytes", "decode_header_value", "discover",
    "done_paths", "entries_from_inventory", "entries_from_root", "extract_from_mail",
    "format_table", "fragment_eml", "header", "html_to_text", "index_row", "iter_mail_files", "iter_mbox",
    "iter_parts", "load_mail_file", "load_message", "msg_to_eml", "profile_layout", "sniff_kind",
    "store_outdir", "summarize", "tnef_attachments", "utc_timestamp",
]
