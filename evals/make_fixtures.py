"""Build the synthetic disk images used by the evals of this skill.

Two images, both made up from scratch (fictitious names, example.com addresses):

- ``basic-ntfs-disk.img``: a basic MBR disk with one NTFS partition holding a Windows 7 style
  profile. Windows Live Mail stores one .eml per message under AppData/Local; one message
  carries an image-only scanned receipt (needs OCR), a Portuguese mail thread about buying a
  forklift spans Inbox, Sent Items and a deleted record in Deleted Items.
- ``dynamic-ldm-disk.img``: a GPT dynamic disk (LDM) whose NTFS volume is spanned over two
  extents with a small FAT32 volume between them, holding a Windows XP style profile with
  Outlook Express .dbx stores. One message carries the signed agreement as a text PDF.

The images are built with the repository's test builders (tests/builders_*.py), so this script
only works from a clone of the repository, not from an installed copy of the skill. NTFS
structures are written by the pure-Python builder: mkntfs and ntfscp are NOT needed (ntfscp
cannot create folders, and the mail stores need deep Windows profile folders). The basic image
needs ``pdftoppm`` (poppler) to render the scanned pages.

Usage:
    python3 make_fixtures.py OUTDIR                 # both images
    python3 make_fixtures.py OUTDIR --only basic    # basic-ntfs-disk.img only
    python3 make_fixtures.py OUTDIR --only ldm      # dynamic-ldm-disk.img only
"""
from __future__ import annotations

import argparse
import hashlib
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

REPO = Path(__file__).resolve().parents[1]
TESTS = REPO / "tests"
if not (TESTS / "builders_ntfs.py").is_file():
    raise SystemExit(f"make_fixtures: {TESTS} not found; run this script from a clone of the repository")
sys.path.insert(0, str(TESTS))

import builders_disk  # noqa: E402
import builders_mail  # noqa: E402
import builders_ntfs  # noqa: E402
import builders_pdf  # noqa: E402

BASIC_IMAGE = "basic-ntfs-disk.img"
LDM_IMAGE = "dynamic-ldm-disk.img"
SECTOR = 512
PARTITION_START = 2048
BRT = timezone(timedelta(hours=-3))

ALICE = ("Alice Example", "alice@example.com")
BOB = ("Bob Example", "bob@example.com")
CAROL = ("Carol Sample", "carol.sample@example.com")
DAVE = ("Dave Sample", "dave.sample@example.com")
EVE = ("Eve Sample", "eve@example.com")
NEWS = ("ACME News", "news@example.com")

Person = Tuple[str, str]
Attachment = Tuple[str, str, bytes]  # file name, MIME type, bytes


# ------------------------------------------------------------------ mail helpers

def addr(person: Person) -> str:
    """Return an RFC 5322 address with display name."""
    return f"{person[0]} <{person[1]}>"


def make_eml(sender: Person, to: Sequence[Person], subject: str, when: datetime, body: str,
             cc: Sequence[Person] = (), attachments: Sequence[Attachment] = (),
             mailer: str = "Microsoft Windows Live Mail 15.4.3555.308") -> bytes:
    """Return one RFC 822 message (CRLF line ends, base64 attachments)."""
    msg = EmailMessage()
    msg["From"] = addr(sender)
    msg["To"] = ", ".join(addr(p) for p in to)
    if cc:
        msg["Cc"] = ", ".join(addr(p) for p in cc)
    msg["Subject"] = subject
    msg["Date"] = format_datetime(when)
    msg["Message-ID"] = f"<{when.strftime('%Y%m%d%H%M%S')}.{sender[1].split('@')[0]}@example.com>"
    msg["X-Mailer"] = mailer
    msg.set_content(body)
    for name, mime, data in attachments:
        maintype, subtype = mime.split("/", 1)
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    if attachments:  # fixed boundary: identical bytes (and file names) on every build
        msg.set_boundary(f"----=_NextPart_{when.strftime('%Y%m%d%H%M%S')}")
    return msg.as_bytes(policy=msg.policy.clone(linesep="\r\n"))


def filetime(when: datetime) -> int:
    """Return the NTFS FILETIME of an aware datetime."""
    return builders_ntfs.filetime(when.astimezone(timezone.utc))


# ------------------------------------------------------------------ PDFs

def scanned_pdf(lines: Sequence[str], workdir: Path, name: str) -> bytes:
    """Render text lines into an image-only PDF (a scan without text layer)."""
    if not shutil.which("pdftoppm"):
        raise SystemExit("make_fixtures: pdftoppm not found (brew install poppler / sudo apt install poppler-utils)")
    text = workdir / f"{name}.text.pdf"
    out = workdir / f"{name}.pdf"
    builders_pdf.text_pdf(str(text), [list(lines)], font_size=22)
    builders_pdf.image_pdf_from_pdf(str(text), str(out), dpi=200)
    return out.read_bytes()


def text_pdf(pages: Sequence[Sequence[str]], workdir: Path, name: str) -> bytes:
    """Return a PDF with a real text layer."""
    out = workdir / f"{name}.pdf"
    builders_pdf.text_pdf(str(out), [list(p) for p in pages], font_size=16)
    return out.read_bytes()


def rtf(text: str) -> bytes:
    """Return a minimal RTF document."""
    body = "\\par\n".join(text.splitlines())
    return ("{\\rtf1\\ansi\\ansicpg1252\\deff0{\\fonttbl{\\f0 Arial;}}\\f0\\fs22\n" + body + "}\n").encode("cp1252")


# ------------------------------------------------------------------ volume helpers

class Tree:
    """Thin wrapper over SynthNtfs that creates folders on demand from POSIX paths."""

    def __init__(self, vol: builders_ntfs.SynthNtfs) -> None:
        self.vol = vol
        self.dirs: Dict[str, int] = {"": builders_ntfs.ROOT}

    def mkdir(self, path: str, when: Optional[datetime] = None) -> int:
        """Create every folder of path (if missing) and return the last record number."""
        parent = ""
        for part in [p for p in path.strip("/").split("/") if p]:
            key = f"{parent}/{part}"
            if key not in self.dirs:
                kw = {"mtime": filetime(when), "ctime": filetime(when)} if when else {}
                self.dirs[key] = self.vol.add_dir(part, self.dirs[parent], index="alloc", **kw)
            parent = key
        return self.dirs[parent]

    def put(self, path: str, data: bytes, when: datetime, deleted: bool = False) -> int:
        """Add a file at path with the given modification/creation time."""
        folder, _, name = path.rpartition("/")
        parent = self.mkdir(folder, when)
        return self.vol.add_file(name, data, parent, mtime=filetime(when), ctime=filetime(when),
                                 deleted=deleted)


def write_mbr_disk(path: Path, volume: bytes) -> None:
    """Write a basic MBR disk with one NTFS partition (type 0x07) at sector 2048."""
    sectors = len(volume) // SECTOR
    total = PARTITION_START + sectors + 2048
    mbr = builders_disk.mbr_sector([(0x80, 0x07, PARTITION_START, sectors)])
    builders_disk.write_image(path, total, {0: mbr, PARTITION_START: volume})


# ------------------------------------------------------------------ basic disk (Windows 7, WLM)

WLM = "/Users/alice/AppData/Local/Microsoft/Windows Live Mail"
ACCOUNT = f"{WLM}/ACME Mail (pop.example.com)"


def d(year: int, month: int, day: int, hour: int = 10, minute: int = 0) -> datetime:
    """Return a Brasilia-time datetime (the synthetic office's time zone)."""
    return datetime(year, month, day, hour, minute, tzinfo=BRT)


def basic_mails(workdir: Path) -> List[Tuple[str, datetime, bytes, bool]]:
    """Return (folder, date, eml bytes, deleted) for the Windows Live Mail store."""
    receipt = scanned_pdf(["ACME COMPUTER SERVICE", "RECEIPT No. R-58213",
                           "Laptop repair - paid in full", "Total: 1,250.00   Date: 15/03/2011"],
                          workdir, "receipt")
    delivery = scanned_pdf(["ACME OFFICE SUPPLY", "DELIVERY NOTE No. D-77120",
                            "10 boxes of copy paper", "Received: 04/04/2011"], workdir, "delivery")
    topic = "Compra da empilhadeira nova"
    mails = [
        ("Inbox", d(2010, 11, 20), make_eml(BOB, [ALICE], "Receipt for the printer", d(2010, 11, 20),
         "Hi Alice,\n\nthe receipt for the toner is number R-31877; I saved the PDF in your Documents.\n\nBob"),
         False),
        ("Inbox", d(2011, 2, 10), make_eml(NEWS, [ALICE], "Spring offers", d(2011, 2, 10),
         "Spring offers on printers and paper. Unsubscribe at example.com."), False),
        ("Inbox", d(2011, 3, 2), make_eml(BOB, [ALICE], "Laptop repair", d(2011, 3, 2),
         "Alice,\n\nthe ACME service desk says the laptop repair costs 1,250.00. "
         "I will pay it and send you the paperwork.\n\nBob"), False),
        ("Inbox", d(2011, 3, 16, 9, 12), make_eml(BOB, [ALICE], "scan", d(2011, 3, 16, 9, 12),
         "Here it is.\n\nBob", attachments=[("SCAN0001.PDF", "application/pdf", receipt)]), False),
        ("Inbox", d(2011, 4, 5), make_eml(CAROL, [ALICE], "Delivery note", d(2011, 4, 5),
         "Alice, the delivery note is attached.\n\nCarol",
         attachments=[("SCAN0002.PDF", "application/pdf", delivery)]), False),
        ("Inbox", d(2012, 5, 3, 8, 40), make_eml(DAVE, [ALICE], topic, d(2012, 5, 3, 8, 40),
         "Prezada Alice,\n\nsegue nossa proposta para a empilhadeira elétrica ACME E-25: "
         "R$ 98.000,00 à vista, entrega em 30 dias.\n\nAtenciosamente,\nDave Sample",
         cc=[BOB]), False),
        ("Sent Items", d(2012, 5, 4, 14, 5), make_eml(ALICE, [CAROL], f"Fwd: {topic}", d(2012, 5, 4, 14, 5),
         "Carol, pode analisar a proposta do fornecedor abaixo? Achei o preço alto.\n\nAlice\n\n"
         "----- Original Message -----\nFrom: Dave Sample\nSubject: " + topic), False),
        ("Inbox", d(2012, 5, 10, 17, 30), make_eml(CAROL, [ALICE], f"Re: Fwd: {topic}", d(2012, 5, 10, 17, 30),
         "Alice,\n\nanalisei a proposta: dá para pedir 5% de desconto e incluir o treinamento dos "
         "operadores.\n\nCarol Sample\nFinanceiro"), False),
        ("Sent Items", d(2012, 5, 12, 11, 0), make_eml(ALICE, [DAVE], f"Re: {topic}", d(2012, 5, 12, 11, 0),
         "Prezado Dave,\n\nfechamos com 5% de desconto se o treinamento dos operadores estiver "
         "incluído.\n\nAlice Example", cc=[BOB]), False),
        ("Deleted Items", d(2012, 5, 20, 16, 45), make_eml(DAVE, [ALICE], f"Re: {topic}", d(2012, 5, 20, 16, 45),
         "Alice,\n\nde acordo com os 5% e o treinamento. Entrega em 01/06/2012.\n\nDave"),
         True),
        ("Inbox", d(2012, 6, 10), make_eml(EVE, [ALICE], "Aluguel de empilhadeira para a feira", d(2012, 6, 10),
         "Alice, segue o orçamento do aluguel de uma empilhadeira para os dois dias da feira.\n\nEve"),
         False),
    ]
    return mails


def build_basic(out: Path, workdir: Path) -> Path:
    """Build basic-ntfs-disk.img and return its path."""
    vol = builders_ntfs.SynthNtfs(cluster_size=512, record_size=1024, mft_records=256,
                                  total_clusters=32768)
    tree = Tree(vol)
    install = d(2010, 6, 1)
    tree.put("/Windows/System32/drivers/etc/hosts", b"127.0.0.1 localhost\r\n", install)
    tree.put("/Windows/System32/notepad.exe", b"MZ" + bytes(510), install)
    tree.put("/Program Files/Windows Live/Mail/wlmail.exe", b"MZ" + bytes(1022), install)
    tree.put("/Users/alice/Desktop/Repair quote ACME.rtf",
             rtf("ACME Computer Service\nQuote Q-2011-031\nLaptop repair estimate: 1,250.00\n"
                 "This is a quote, not a receipt."), d(2011, 2, 28))
    tree.put("/Users/alice/Documents/Receipts/2010 printer toner receipt.pdf",
             text_pdf([["ACME OFFICE SUPPLY", "RECEIPT No. R-31877", "Printer toner", "Total: 89.90"]],
                      workdir, "toner"), d(2010, 11, 21))
    tree.put("/Users/alice/Documents/Compras/empilhadeira.txt",
             "Empilhadeira nova: pedir proposta ao fornecedor. Falar com Carol.\r\n".encode("cp1252"),
             d(2012, 5, 2))
    tree.put(f"{WLM}/Mail.MSMessageStore", b"\xef\xcd\xab\x89" + bytes(4092), d(2012, 6, 10))
    tree.put(f"{ACCOUNT}/account{{6F1A2B3C-4D5E-4F60-8172-93A4B5C6D7E8}}.oeaccount",
             ("<?xml version=\"1.0\" encoding=\"utf-16\"?><MessageAccount>"
              "<Account_Name type=\"SZ\">ACME Mail</Account_Name>"
              "<POP3_Server type=\"SZ\">pop.example.com</POP3_Server>"
              "<SMTP_Email_Address type=\"SZ\">alice@example.com</SMTP_Email_Address>"
              "</MessageAccount>").encode("utf-16"), install)
    for folder, when, data, deleted in basic_mails(workdir):
        digest = hashlib.sha1(data).hexdigest().upper()  # opaque, stable names like WLM's
        name = f"{{{digest[:8]}-{digest[8:12]}-{digest[12:16]}-{digest[16:20]}-{digest[20:32]}}}.eml"
        tree.put(f"{ACCOUNT}/{folder}/{name}", data, when, deleted=deleted)
    path = out / BASIC_IMAGE
    write_mbr_disk(path, vol.build())
    return path


# ------------------------------------------------------------------ dynamic disk (Windows XP, OE)

XP = "/Documents and Settings/alice"
OE = f"{XP}/Local Settings/Application Data/Identities/{{3F2504E0-4F89-11D3-9A0C-0305E82C3301}}" \
     "/Microsoft/Outlook Express"
OE_MAILER = "Microsoft Outlook Express 6.00.2900.2180"


def build_ldm(out: Path, workdir: Path) -> Path:
    """Build dynamic-ldm-disk.img (spanned NTFS Volume1 around a FAT32 Volume2)."""
    sectors = builders_disk.VOL1_A[1] + builders_disk.VOL1_B[1]
    vol = builders_ntfs.SynthNtfs(cluster_size=512, record_size=1024, mft_records=128,
                                  total_clusters=sectors)
    tree = Tree(vol)
    signed = text_pdf([["MAINTENANCE AGREEMENT MA-2006-0917", "ACME Elevators and Alice Example",
                        "Monthly preventive maintenance, 24 months"],
                       ["Signed in two copies on 22 September 2006", "Alice Example   Bob Example"]],
                      workdir, "signed")
    draft = rtf("MAINTENANCE AGREEMENT (DRAFT)\nACME Elevators and Alice Example\n"
                "Agreement number: to be assigned\nNOT SIGNED - for review only")
    inbox = [
        make_eml(BOB, [ALICE], "Maintenance agreement - draft", d(2006, 9, 1),
                 "Alice,\n\nthe draft of the elevator maintenance agreement is attached.\n\nBob",
                 attachments=[("Maintenance agreement draft.rtf", "application/rtf", draft)], mailer=OE_MAILER),
        make_eml(BOB, [ALICE], "Signed agreement", d(2006, 9, 25, 15, 20),
                 "Alice,\n\nattached is the signed copy, scanned at the office.\n\nBob",
                 attachments=[("Maintenance agreement signed.pdf", "application/pdf", signed)],
                 mailer=OE_MAILER),
        make_eml(NEWS, [ALICE], "October newsletter", d(2006, 10, 2),
                 "News about elevators and escalators.", mailer=OE_MAILER),
    ]
    sent = [make_eml(ALICE, [BOB], "Re: Maintenance agreement - draft", d(2006, 9, 2),
                     "Bob, looks fine. Please send me the signed copy when you have it.\n\nAlice",
                     mailer=OE_MAILER)]
    tree.put(f"{OE}/Folders.dbx", builders_mail.dbx([], folders=True), d(2006, 10, 2))
    tree.put(f"{OE}/Inbox.dbx", builders_mail.dbx(inbox), d(2006, 10, 2))
    tree.put(f"{OE}/Sent Items.dbx", builders_mail.dbx(sent), d(2006, 9, 2))
    tree.put(f"{XP}/My Documents/Contracts/Maintenance agreement draft.rtf", draft, d(2006, 9, 1, 11))
    tree.put(f"{XP}/My Documents/Invoices/elevator invoice 2005.rtf",
             rtf("ACME Elevators\nInvoice 2005-114\nRepair of the door sensor"), d(2005, 7, 14))
    volume1 = vol.build()
    assert len(volume1) == sectors * SECTOR
    fat = builders_disk.fat_boot("fat32") + bytes((builders_disk.VOL2[1] - 1) * SECTOR)
    path = out / LDM_IMAGE
    builders_disk.build_ldm_disk(path, scheme="gpt", vol1=volume1, vol2=fat)
    return path


# ------------------------------------------------------------------ CLI

BUILDERS = {"basic": build_basic, "ldm": build_ldm}


def main(argv: Optional[List[str]] = None) -> int:
    """Build the requested images into OUTDIR and print their paths."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                     formatter_class=argparse.RawDescriptionHelpFormatter,
                                     epilog="example: python3 make_fixtures.py work/fixtures --only basic")
    parser.add_argument("outdir", help="folder for the images (created if missing)")
    parser.add_argument("--only", choices=sorted(BUILDERS), action="append",
                        help="build only this image (repeatable; default: both)")
    args = parser.parse_args(argv)
    out = Path(args.outdir)
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="lwds-fixtures-") as tmp:
        for name in args.only or sorted(BUILDERS):
            print(BUILDERS[name](out, Path(tmp)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
