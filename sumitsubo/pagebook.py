"""A PDF as a book of page pictures for the reader, for books where the page is the point: a
picture book, a graded reader with a drawing on every page.

The reader opens such a book with Matcha Reader's manga reader, which shows each page whole and
lets a word on it be looked up. Its format (a `.matcha` file) is Matcha Reader's, and this module
writes it as Matcha's own converter does (tools/manga_convert/convert_manga.py and
scripts/pack_matcha.py, MIT, (c) 2026 Eszter Schuffert), minus what a PDF with its own text does
not need: no panels are looked for (each page is one panel, the page) and no text is read off the
picture, because the PDF says what is written where. Furigana stays in the picture and out of the
text a lookup sees.

Inside the file, a ZIP whose entries are stored uncompressed:
    matcha.idx    where each entry is, by the hash of its name (first, so the reader finds it at once)
    panels.idx    per page: where its record is in panels.dat, and the picture's size
    panels.dat    per page: its panels, and per panel its blocks of text with a box per line
    page_NNNN.jpg the pictures, from 0000
    toc.idx, meta.bin   the contents (just "Cover") and the title, author and language
"""
from __future__ import annotations

import io
import struct
import time
import zlib
from pathlib import Path

from . import ingest

SCREENS = {"x3": ("Xteink X3", (528, 792)), "480x800": ("Seeed Sticky, Xteink X4", (480, 800))}
DEFAULT_SCREEN = "x3"
FORMAT = 3                    # of panels.idx/panels.dat: per-block line boxes


def screen(name: str | None) -> tuple[int, int]:
    return SCREENS.get(name or DEFAULT_SCREEN, SCREENS[DEFAULT_SCREEN])[1]


def _blocks(lines: list[dict], scale: float, height: float) -> list[dict]:
    """The page's text as blocks for a lookup: paragraphs, each with the box of every line, in the
    picture's pixels (a PDF measures up from the foot of the page, a picture down from its top)."""
    def box(ln):
        return (int(ln["left"] * scale), int((height - ln["top"]) * scale), int(ln["right"] * scale) + 1, int((height - ln.get("foot", ln["bottom"])) * scale) + 1)

    out, used = [], 0
    for para in ingest._pdf_paragraphs(lines):       # noqa: SLF001 - the same paragraphs the sentences come from
        own = lines[used:used + para["lines"]]
        used += para["lines"]
        if not own or not ingest.JAPANESE.search(para["text"]):
            continue
        boxes = [box(ln) for ln in own]
        out.append(dict(text="\n".join(ln["text"].strip() for ln in own), lines=boxes,
                        box=(min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))))
    return out


def _page_record(width: int, height: int, blocks: list[dict]) -> bytes:
    """One page in panels.dat: a single panel, the whole page, with its blocks of text."""
    clip = lambda v, top: max(0, min(top, v))   # noqa: E731
    buf = struct.pack("BB", 1, 0)
    buf += struct.pack("<HHHHBBH", 0, 0, width, height, min(len(blocks), 255), 0, 0)   # box, texts, no translation
    buf += struct.pack("<HHHH", 0, 0, width, height)                                    # what to show of it: all
    for b in blocks[:255]:
        x1, y1, x2, y2 = (clip(b["box"][0], width), clip(b["box"][1], height), clip(b["box"][2], width), clip(b["box"][3], height))
        text = b["text"].encode("utf-8")[:0xFFFF]
        buf += struct.pack("<HHHHH", x1, y1, x2 - x1, y2 - y1, len(text)) + text
        lines = b["lines"][:255]
        buf += struct.pack("<BB", len(lines), 0)                                        # horizontal writing
        for lx1, ly1, lx2, ly2 in lines:
            lx1, ly1, lx2, ly2 = clip(lx1, width), clip(ly1, height), clip(lx2, width), clip(ly2, height)
            buf += struct.pack("<HHHH", lx1, ly1, lx2 - lx1, ly2 - ly1)
    return buf


def _fnv1a(name: bytes) -> int:
    h = 2166136261
    for b in name:
        h = ((h ^ b) * 16777619) & 0xFFFFFFFF
    return h


def _pack(entries: list[tuple[str, bytes]], out: Path) -> None:
    """The entries as one .matcha: a ZIP, everything stored, matcha.idx first."""
    names = [n.encode("utf-8") for n, _ in entries]
    hashes = [_fnv1a(n) for n in names]
    if len(set(hashes)) != len(hashes):
        raise ValueError("two entry names share a hash")
    offset = 30 + len("matcha.idx") + 12 + 12 * len(entries)
    places = []
    for name, (_, data) in zip(names, entries):
        places.append(offset + 30 + len(name))
        offset += 30 + len(name) + len(data)
    index = b"MTCH" + struct.pack("<II", 1, len(entries))
    for h, place, (_, data) in sorted(zip(hashes, places, entries)):
        index += struct.pack("<III", h, place, len(data))
    t = time.localtime()
    dos_t, dos_d = (t.tm_hour << 11) | (t.tm_min << 5) | (t.tm_sec // 2), ((t.tm_year - 1980) << 9) | (t.tm_mon << 5) | t.tm_mday
    central = []
    tmp = out.with_suffix(".tmp")
    with open(tmp, "wb") as f:
        for name, data in [(b"matcha.idx", index)] + [(n, d) for n, (_, d) in zip(names, entries)]:
            at, crc = f.tell(), zlib.crc32(data) & 0xFFFFFFFF
            f.write(struct.pack("<IHHHHHIIIHH", 0x04034B50, 10, 0x0800, 0, dos_t, dos_d, crc, len(data), len(data), len(name), 0) + name + data)
            central.append(struct.pack("<IHHHHHHIIIHHHHHII", 0x02014B50, 0x031E, 10, 0x0800, 0, dos_t, dos_d, crc, len(data), len(data),
                                       len(name), 0, 0, 0, 0, 0o100644 << 16, at) + name)
        start = f.tell()
        f.write(b"".join(central))
        f.write(struct.pack("<IHHHHIIH", 0x06054B50, 0, 0, len(central), len(central), f.tell() - start, start, 0))
    tmp.replace(out)


def make(pdf: Path, out: Path, title: str, author: str = "", fit: tuple[int, int] = SCREENS[DEFAULT_SCREEN][1]) -> dict:
    """Write `pdf` as the page book `out` (a .matcha), its pages fitted to a screen of `fit` pixels.
    Returns {"pages", "blocks"}: how many pages, and how many blocks of text a lookup can reach."""
    import pypdfium2  # noqa: PLC0415

    doc = pypdfium2.PdfDocument(str(pdf))
    entries, records, sizes, total = [], [], [], 0
    try:
        for i in range(len(doc)):
            page = doc[i]
            pw, ph = page.get_size()
            box = fit if ph >= pw else (fit[1], fit[0])          # the reader turns a wide page on its side
            scale = min(box[0] / pw, box[1] / ph)
            img = page.render(scale=scale, grayscale=True).to_pil().convert("L")
            data = io.BytesIO()
            img.save(data, "JPEG", quality=90)
            entries.append((f"page_{i:04d}.jpg", data.getvalue()))
            blocks = _blocks(ingest.pdf_body(ingest._pdf_lines(page.get_textpage())), scale, ph)   # noqa: SLF001
            total += len(blocks)
            records.append(_page_record(img.width, img.height, blocks))
            sizes.append(img.size)
    finally:
        doc.close()
    if not entries:
        raise ValueError("The PDF has no pages.")
    idx, at = struct.pack("<II", FORMAT, len(records)), 0
    for rec, (w, h) in zip(records, sizes):
        idx += struct.pack("<IIHH", at, len(rec), w, h)
        at += len(rec)
    cover = "Cover".encode()
    toc = struct.pack("<II", 1, 1) + struct.pack("<IH", 0, len(cover)) + cover
    t, a, lang = title.encode("utf-8")[:0xFFFF], author.encode("utf-8")[:0xFFFF], b"ja"
    meta = struct.pack("<IHH", 1, len(t), len(a)) + t + a + struct.pack("<H", len(lang)) + lang
    out.parent.mkdir(parents=True, exist_ok=True)
    _pack(sorted(entries + [("panels.idx", idx), ("panels.dat", b"".join(records)), ("toc.idx", toc), ("meta.bin", meta)]), out)
    return dict(pages=len(records), blocks=total)
