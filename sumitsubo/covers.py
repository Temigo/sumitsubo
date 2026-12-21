"""Covers for the books sent to a reader.

The reader shows the cover an EPUB names in its package file. A book made here from Aozora Bunko
has none, and neither have many EPUBs of one's own: `make` typesets one from the title and the
author, and `put` writes any picture into the EPUB as its cover. The book of a source is changed
in a copy under the data folder; a file of yours elsewhere is left as it was.
"""
from __future__ import annotations

import io
import re
import shutil
import zipfile
from pathlib import Path

from . import config, db

W, H = 600, 900          # pixels: more than either reader shows, and small in the file
NAME = "sumitsubo-cover.jpg"
ITEM = "sumitsubo-cover"


def jpeg(data: bytes) -> bytes:
    """Any picture as a plain (not progressive) JPEG no larger than W x H: what the reader decodes."""
    from PIL import Image, ImageOps  # noqa: PLC0415
    im = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))
    if im.mode in ("RGBA", "LA", "P"):
        im = im.convert("RGBA")
        flat = Image.new("RGB", im.size, "white")
        flat.paste(im, mask=im.split()[-1])
        im = flat
    im = im.convert("RGB")
    im.thumbnail((W, H), Image.LANCZOS)
    out = io.BytesIO()
    im.save(out, "JPEG", quality=85, progressive=False)
    return out.getvalue()


def _columns(text: str, per: int) -> list[str]:
    return [text[i:i + per] for i in range(0, len(text), per)]


TURNED = {"ー": "｜", "－": "｜", "—": "｜", "―": "｜", "-": "｜", "〜": "≀", "～": "≀", "（": "︵", "）": "︶", "(": "︵", ")": "︶",
          "「": "﹁", "」": "﹂", "『": "﹃", "』": "﹄", "…": "︙", "、": "︑", "。": "︒"}


def make(title: str, author: str = "", font: tuple[str, int] | None = None) -> bytes | None:
    """A plain cover: the title set vertically, right to left, the author under a rule. None when
    no Japanese font is to be found (the setting "big_font" names one)."""
    from PIL import Image, ImageDraw, ImageFont  # noqa: PLC0415
    if not font:
        return None
    title = re.sub(r"\s+", " ", title or "").strip() or "無題"
    author = re.sub(r"\s+", " ", author or "").strip()
    im = Image.new("L", (W, H), 255)
    d = ImageDraw.Draw(im)
    d.rectangle((24, 24, W - 25, H - 25), outline=0, width=3)
    d.rectangle((34, 34, W - 35, H - 35), outline=0, width=1)
    top, bottom = 90, H - (230 if author else 90)
    room_h, room_w = bottom - top, W - 160
    latin = not re.search(r"[\u3040-\u30ff\u3400-\u9fff]", title)
    if latin:                                  # a title in Latin letters reads across
        size = 64
        while size > 22:
            f = ImageFont.truetype(font[0], size, index=font[1])
            lines, line = [], ""
            for word in title.split(" "):
                trial = (line + " " + word).strip()
                if d.textlength(trial, font=f) <= room_w or not line:
                    line = trial
                else:
                    lines.append(line)
                    line = word
            lines.append(line)
            if len(lines) * size * 1.3 <= room_h and all(d.textlength(x, font=f) <= room_w for x in lines):
                break
            size -= 4
        y = top + (room_h - len(lines) * size * 1.3) / 2
        for x in lines:
            d.text(((W - d.textlength(x, font=f)) / 2, y), x, font=f, fill=0)
            y += size * 1.3
    else:
        chars = "".join(TURNED.get(c, c) for c in title if c != " ")
        size = 120
        while size > 26:                        # the largest size at which the columns fit
            per = max(1, int(room_h // (size * 1.08)))
            cols = _columns(chars, per)
            if len(cols) * size * 1.25 <= room_w:
                break
            size -= 4
        per = max(1, int(room_h // (size * 1.08)))
        if len(chars) > per and len(chars) % per and len(chars) % per < 3:      # no column of one or two characters
            per = -(-len(chars) // -(-len(chars) // per))
        cols = _columns(chars, per)
        f = ImageFont.truetype(font[0], size, index=font[1])
        x = (W + len(cols) * size * 1.25) / 2 - size * 1.125
        for col in cols:                        # the first column on the right
            y = top + (room_h - len(cols[0]) * size * 1.08) / 2
            for c in col:
                d.text((x + size / 2, y + size / 2), c, font=f, fill=0, anchor="mm")
                y += size * 1.08
            x -= size * 1.25
    if author:
        d.line((W / 2 - 60, H - 190, W / 2 + 60, H - 190), fill=0, width=2)
        size = 40
        f = ImageFont.truetype(font[0], size, index=font[1])
        while size > 18 and d.textlength(author, font=f) > W - 140:
            size -= 2
            f = ImageFont.truetype(font[0], size, index=font[1])
        d.text((W / 2, H - 140), author, font=f, fill=0, anchor="mm")
    out = io.BytesIO()
    im.save(out, "JPEG", quality=88, progressive=False)
    return out.getvalue()


def _opf(z: zipfile.ZipFile) -> str:
    box = z.read("META-INF/container.xml").decode("utf-8", "replace")
    m = re.search(r'full-path\s*=\s*["\']([^"\']+)["\']', box)
    if not m or m.group(1) not in z.namelist():
        raise ValueError("This EPUB does not say where its package file is.")
    return m.group(1)


def has(path: Path) -> bool:
    """Whether the EPUB names a cover the reader would find."""
    try:
        with zipfile.ZipFile(path) as z:
            opf = z.read(_opf(z)).decode("utf-8", "replace")
    except (OSError, KeyError, ValueError, zipfile.BadZipFile):
        return False
    return bool(re.search(r'<(?:\w+:)?meta\b[^>]*\bname\s*=\s*["\']cover["\']', opf) or re.search(r'properties\s*=\s*["\'][^"\']*\bcover-image\b', opf))


def put(path: Path, picture: bytes) -> Path:
    """Write the picture into the EPUB as its cover, in place of any cover it names. The other
    files are copied as they are."""
    data = jpeg(picture)
    tmp = path.with_suffix(path.suffix + ".part")
    with zipfile.ZipFile(path) as z:
        name = _opf(z)
        opf = z.read(name).decode("utf-8")
        folder = name.rsplit("/", 1)[0] + "/" if "/" in name else ""
        # Take away what named a cover before: the reader takes the first it finds.
        opf = re.sub(r'\s*<(?:\w+:)?meta\b[^>]*\bname\s*=\s*["\']cover["\'][^>]*?(?:/>|>\s*</(?:\w+:)?meta>)', "", opf)
        opf = re.sub(r'\s*<(?:\w+:)?item\b[^>]*\bid\s*=\s*["\']' + ITEM + r'["\'][^>]*/>', "", opf)
        opf = re.sub(r'(properties\s*=\s*["\'])([^"\']*)(["\'])',
                     lambda m: m.group(1) + " ".join(w for w in m.group(2).split() if w != "cover-image") + m.group(3), opf)
        opf = re.sub(r'\s+properties\s*=\s*["\']\s*["\']', "", opf)
        meta = re.search(r"</((?:\w+:)?)metadata>", opf)
        mani = re.search(r"</((?:\w+:)?)manifest>", opf)
        if not meta or not mani:
            raise ValueError("This EPUB's package file has no metadata or no manifest.")
        opf = opf[:mani.start()] + f'<{mani.group(1)}item id="{ITEM}" href="{NAME}" media-type="image/jpeg" properties="cover-image"/>\n' + opf[mani.start():]
        meta = re.search(r"</((?:\w+:)?)metadata>", opf)
        opf = opf[:meta.start()] + f'<{meta.group(1)}meta name="cover" content="{ITEM}"/>\n' + opf[meta.start():]
        with zipfile.ZipFile(tmp, "w") as out:
            for info in z.infolist():           # mimetype stays first and stored, as an EPUB needs
                if info.filename == folder + NAME:
                    continue
                body = opf.encode("utf-8") if info.filename == name else z.read(info.filename)
                out.writestr(info, body, compress_type=info.compress_type)
            out.writestr(folder + NAME, data, compress_type=zipfile.ZIP_STORED)
    tmp.replace(path)
    return path


def book_of(con, sid: int) -> Path:
    """The EPUB of a source, as a copy under the data folder that may be changed."""
    s = con.execute("SELECT book FROM sources WHERE id=?", (sid,)).fetchone()
    p = config.resolve(s["book"]) if s and s["book"] else None
    if not p or not p.exists() or p.suffix.lower() != ".epub":
        raise ValueError("A cover goes into an EPUB. This source has none: a text file has no cover, and a picture book shows its first page.")
    own = config.data_dir() / "books" / str(sid)
    if own.resolve() not in p.resolve().parents:
        own.mkdir(parents=True, exist_ok=True)
        p = Path(shutil.copy2(p, own / p.name))
        con.execute("UPDATE sources SET book=? WHERE id=?", (config.rel(p), sid))
    return p


def set_for(con, sid: int, picture: bytes | None = None) -> Path:
    """Give the book of a source a cover: the picture, or one typeset from its title."""
    from . import device  # noqa: PLC0415
    p = book_of(con, sid)
    if picture is None:
        title, author = "", ""
        with zipfile.ZipFile(p) as z:
            opf = z.read(_opf(z)).decode("utf-8", "replace")
        m = re.search(r"<dc:title[^>]*>([^<]+)</dc:title>", opf)
        a = re.search(r"<dc:creator[^>]*>([^<]+)</dc:creator>", opf)
        import html  # noqa: PLC0415
        title = html.unescape(m.group(1)) if m else con.execute("SELECT title FROM sources WHERE id=?", (sid,)).fetchone()["title"]
        author = html.unescape(a.group(1)) if a else ""
        picture = make(title, author, device.big_font(con))
        if picture is None:
            raise ValueError("No Japanese font was found to set a cover with. Name one under Settings (the font of the large characters), or give a picture.")
    return put(p, picture)
