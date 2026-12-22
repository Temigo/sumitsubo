"""Taking a source in: a video link, a document link, a local file, or pasted text.

Each source becomes a list of sentences, with start and end times when it has audio. The heavy
work is done by Anki Miner's API (see ankiminer.py); this module decides which route a source takes.
"""
import faulthandler
import json
import re
import shutil
import subprocess
import time
import traceback
import urllib.parse
import urllib.request
from pathlib import Path

from . import analyze, ankiminer, aozora, config, db, ocr, pages, quality

DOC_EXT = {".pdf", ".epub", ".txt", ".md", ".html", ".htm"}
SUB_EXT = {".srt", ".vtt", ".ass", ".ssa"}
AUDIO_EXT = {".mp3", ".m4a", ".wav", ".flac", ".ogg", ".opus", ".aac"}
VIDEO_EXT = {".mp4", ".mkv", ".webm", ".mov", ".avi"}
JAPANESE = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")
BOOK_EXT = {".epub", ".txt", ".md"}       # what a Sumitsubo Reader opens as a book
VIDEO_HOSTS = ("youtube.com", "youtu.be", "nicovideo.jp", "bilibili.com", "vimeo.com")


def is_url(s: str) -> bool:
    return bool(re.match(r"https?://", s or ""))


def classify(target: str) -> str:
    """video-url, aozora, doc-url, web-url, subtitle, media, doc, or text."""
    if is_url(target):
        if aozora.is_aozora(target):
            return "aozora"
        host = urllib.parse.urlparse(target).netloc.lower()
        ext = Path(urllib.parse.urlparse(target).path).suffix.lower()
        if any(h in host for h in VIDEO_HOSTS):
            return "video-url"
        return "doc-url" if ext in DOC_EXT - {".html", ".htm"} else "web-url"
    ext = Path(target).suffix.lower()
    return "subtitle" if ext in SUB_EXT else "media" if ext in AUDIO_EXT | VIDEO_EXT else "doc"


def add(con, target: str | None = None, text: str | None = None, title: str | None = None, tags: str = "",
        series: str = "", media: str | None = None, reader: bool = False, pages: bool = False, skip: str = "", book: bool = False) -> int:
    """Register a source for processing and return its id. Files are copied into the data folder.
    pages: a PDF goes to the reader as a book of its pages (a picture book), and is sent.
    book: a PDF of running text goes to the reader as a book set again from its text (paperbook), and is sent.
    skip: pages of a PDF whose text is not to be read, as "2, 11-12"."""
    data = config.data_dir()
    if text and not target:
        n = con.execute("SELECT COALESCE(MAX(id),0)+1 FROM sources").fetchone()[0]
        f = data / "media" / f"pasted-{n}.txt"
        f.write_text(text, encoding="utf-8")
        target, kind = str(f), "text"
        title = title or text.strip().splitlines()[0][:40]
    else:
        kind = classify(target)
        if not is_url(target):
            src = Path(target).expanduser()
            if not src.exists():
                raise FileNotFoundError(f"No such file: {target}")
            if data.resolve() not in src.resolve().parents:
                dest = data / "media" / src.name
                if dest.resolve() != src.resolve():
                    shutil.copy2(src, dest)
                target = str(dest)
        title = title or (Path(urllib.parse.urlparse(target).path).stem if is_url(target) else Path(target).stem) or target
    if media and not is_url(media):
        m = Path(media).expanduser()
        dest = data / "media" / m.name
        if dest.resolve() != m.resolve():
            shutil.copy2(m, dest)
        media = str(dest)
    sid = con.execute("INSERT INTO sources(kind, title, origin, series, status, added, media, options, to_reader) VALUES(?,?,?,?,?,?,?,?,?)",
                      (kind, title, target if is_url(target) else config.rel(target), series, "queued", db.now(),
                       config.rel(media) if media else None, json.dumps((dict(pages=1) if pages else dict(reflow=1) if book else {}) | (dict(skip=skip.strip()) if skip.strip() else {})), int(bool(reader or pages or book)))).lastrowid
    db.set_tags(con, sid, tags)
    return sid


# ---- turning a source into sentences -------------------------------------------------------------
def _split_plain(text: str) -> list[dict]:
    """Fallback sentence splitter, used only if Anki Miner's reader is unavailable."""
    out = []
    for para in text.splitlines():
        for s in re.findall(r"[^。！？!?]+[。！？!?」』）]*", para.strip()):
            if len(s.strip()) > 1:
                out.append(dict(text=s.strip(), location=""))
    return out


def read_subtitles(path: Path) -> list[dict]:
    import pysubs2  # noqa: PLC0415 - comes with Anki Miner
    out = []
    for ev in pysubs2.load(str(path)):
        t = re.sub(r"\s+", " ", ev.plaintext).strip()
        if t and not ev.is_comment:
            out.append(dict(text=t, start=ev.start / 1000, end=ev.end / 1000, location=_clock(ev.start / 1000)))
    return out


def _clock(sec: float) -> str:
    return f"{int(sec // 60)}:{int(sec % 60):02d}"


def _download(url: str, dest_dir: Path) -> Path:
    name = Path(urllib.parse.urlparse(url).path).name or "download"
    dest = dest_dir / name
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Sumitsubo)"})
    with urllib.request.urlopen(req, timeout=120) as r:
        dest.write_bytes(r.read())
    return dest


def sentences_for(src, set_stage=lambda s: None, dic=None, parser=None) -> tuple[list[dict], dict]:
    """Return (sentences, updates) for a source row. updates may set title, media."""
    data, work = config.data_dir(), config.data_dir() / "work" / f"source-{src['id']}"
    origin, updates = src["origin"], {}
    kind = src["kind"]
    if kind == "pages":                    # photographs of paper pages, already read one by one in the inbox
        set_stage("putting the pages together")
        opts = json.loads(src["options"] or "{}")
        with db.session() as con:
            again = pages.stale(con, opts.get("pages", []))
            pages.requeue(con, again)
        for n, pid in enumerate(again, 1):      # read by Tesseract before the better reader was installed
            set_stage(f"reading page {n} of {len(again)} again")
            pages.process(pid, dic, parser)
        units, stats = pages.sentences(opts.get("pages", []))
        if not units and stats["left_out"]:
            raise RuntimeError("None of these pages could be read well enough: " +
                               "; ".join(f"{p['name']} ({p['why']})" for p in stats["left_out"][:6]))
        return units, dict(options=json.dumps(opts | dict(ocr="pages", stats=stats)))
    if kind == "saved":                    # words saved in the reader's dictionary, with the sentences they were in
        with db.session() as con:
            book = origin[len("saved:"):] if origin.startswith("saved:") else None
            rows = con.execute("SELECT DISTINCT sentence, book FROM saved WHERE sentence<>''" + (" AND book=?" if book is not None else "") +
                               " ORDER BY taken, guid", (book,) if book is not None else ()).fetchall()
        return [dict(text=r["sentence"], location=(r["book"] or "")[:30]) for r in rows], updates
    if kind == "aozora":
        set_stage("downloading from Aozora Bunko")
        book = aozora.fetch(origin)
        units = aozora.sentences(book)
        if src["id"]:                          # not when only scoring
            set_stage("making the book for the reader")
            out = aozora.to_epub(book, data / "books" / f"{src['id']}" / aozora.file_name(book))
            try:                               # a cover of its title, when this computer has a Japanese font
                from . import covers, device  # noqa: PLC0415
                with db.session() as c2:
                    font = device.big_font(c2)
                picture = covers.make(book.title, book.author, font)
                if picture:
                    covers.put(out, picture)
            except (OSError, ValueError):
                pass
            updates["book"] = config.rel(out)
        if book.title and src["id"] and src["title"] == Path(urllib.parse.urlparse(origin).path).stem:
            updates["title"] = book.title + (f"（{book.author}）" if book.author else "")
        return units, updates
    if kind == "video-url":
        set_stage("downloading and transcribing")
        res = ankiminer.fetch(origin, work)
        updates = dict(media=config.rel(res["video_file"]), title=res.get("title"))
        return read_subtitles(Path(res["subtitle_file"])), updates
    if kind == "doc-url":
        set_stage("downloading")
        path = _download(origin, data / "media")
    elif kind == "web-url":
        path = origin                      # Anki Miner's reader fetches the article text itself
    else:
        path = config.resolve(origin)
    if kind == "subtitle":
        return read_subtitles(path), updates
    if kind == "media":
        set_stage("transcribing")
        sub = ankiminer.transcribe(path, work)
        updates = dict(media=config.rel(path))
        return (read_subtitles(Path(sub)) if sub else []), updates
    set_stage("reading")
    is_pdf = isinstance(path, Path) and path.suffix.lower() == ".pdf"
    if isinstance(path, Path) and path.suffix.lower() in BOOK_EXT and src["id"]:
        updates["book"] = config.rel(path)       # a reader device opens this file as it is
    opts = json.loads(dict(src).get("options") or "{}") if is_pdf else {}
    # a PDF: by its layout, with PDFium
    units, info = pdf_text(path, page_set(opts.get("skip", "")), bool(opts.get("pages"))) if is_pdf else [], {}
    if is_pdf and src["id"] and units and (opts.get("pages") or opts.get("reflow")):
        set_stage("making the page book for the reader" if opts.get("pages") else "setting the text as a book for the reader")
        try:
            updates.update(pdf_book(src, path, "pages" if opts.get("pages") else "text"))
        except ValueError as e:                 # too little text to set: the source is read all the same
            updates["options"] = json.dumps({k: v for k, v in opts.items() if k != "reflow"} | dict(book_note=str(e)))
    if not units:
        try:
            units, info = ankiminer.units(path, work)
        except ankiminer.AnkiMinerError as e:
            if isinstance(path, Path) and path.suffix.lower() in {".txt", ".md"}:
                return _split_plain(path.read_text(encoding="utf-8", errors="replace")), updates
            if not (is_pdf and "text layer" in str(e)):
                raise
            units, info = [], {}            # a scan: there is no text inside
        if is_pdf and not any(JAPANESE.search(u["text"]) for u in units):
            units, layout = ocr.read_pdf(path, work, set_stage)
            updates["options"] = json.dumps(dict(ocr=layout))
    if info.get("title") and info["title"] != Path(str(path)).stem:
        updates["title"] = info["title"]
    return units, updates


def pdf_path(src) -> Path | None:
    """The PDF a source was read from, when it is one and is still here."""
    origin = src["origin"] or ""
    p = (config.data_dir() / "media" / (Path(urllib.parse.urlparse(origin).path).name or "download")) if is_url(origin) else config.resolve(origin)
    return p if p and p.suffix.lower() == ".pdf" and p.exists() else None


def pdf_book(src, path: Path, kind: str) -> dict:
    """Make the book of a PDF source for the reader, as its pages ("pages", pagebook) or as its
    text set again ("text", paperbook). Returns the columns of the source to change: book, options."""
    from . import pagebook  # noqa: PLC0415
    opts = json.loads(dict(src).get("options") or "{}")
    opts = {k: v for k, v in opts.items() if k not in ("pages", "reflow", "page_count", "book_stats", "book_note")}
    title = src["title"] or path.stem
    name = " ".join(re.sub(r'[\\/:*?"<>|]+', " ", title).split())[:60]
    folder = config.data_dir() / "books" / f"{src['id']}"
    with db.session() as con:
        fit = pagebook.screen(db.setting(con, "reader_screen"))
    if kind == "pages":
        out = folder / (name + ".matcha")
        made = pagebook.make(path, out, title, fit=fit)
        return dict(book=config.rel(out), options=json.dumps(opts | dict(pages=1, page_count=made["pages"])))
    from . import covers, device, paperbook  # noqa: PLC0415
    with db.session() as con:
        font = device.big_font(con)
    out = folder / (name + ".epub")
    stats = paperbook.make(path, out, title, skip=page_set(opts.get("skip", "")), fit=fit, cover=covers.make(title, "", font))
    return dict(book=config.rel(out), options=json.dumps(opts | dict(reflow=1, book_stats=stats)))


def _pdf_lines(textpage, apart: float = 0.0) -> list[dict]:
    """A page's lines as PDFium finds them, each with where it sits: text, left, right, top, bottom.
    apart: a line is cut where two characters stand further apart than this many times its height
    (PDFium hands over as one line what stands on one baseline in two columns)."""
    import pypdfium2.raw as raw  # noqa: PLC0415
    lines, cur = [], None
    for i in range(textpage.count_chars()):
        ch = chr(raw.FPDFText_GetUnicode(textpage, i))
        if ch in "\r\n":
            cur = None
            continue
        if ch == "\ufffe":
            continue
        if cur is None:
            cur = dict(text="", left=None, right=0.0, top=0.0, bottom=0.0)
            lines.append(cur)
        cur["text"] += ch
        if ch.strip():
            left, bottom, right, top = textpage.get_charbox(i, loose=True)
            if apart and cur["left"] is not None and left - cur["right"] > apart * max(top - bottom, 6.0):
                cur["text"] = cur["text"][:-1].rstrip()
                cur = dict(text=ch, left=None, right=0.0, top=0.0, bottom=0.0)
                lines.append(cur)
            if cur["left"] is None:
                cur.update(left=left, top=top, bottom=bottom, foot=bottom, n=0)
            cur["right"], cur["foot"], cur["n"] = max(cur["right"], right), min(cur["foot"], bottom), cur["n"] + 1
    return [ln for ln in lines if ln["left"] is not None]


_KANA_ONLY = re.compile(r"[\u3040-\u30ff\u30fc\s\u3000]+")


def pdf_body(lines: list[dict]) -> list[dict]:
    """A page's lines without what is not its text: furigana and bare page numbers.

    Furigana in a PDF is a line of its own: kana only, in smaller type, sitting on top of the line
    it reads. Left in, it would be taken for sentences."""
    out = []
    for ln in lines:
        text = ln["text"].strip()
        if text.isdigit() or re.fullmatch(r"-\s*\d+\s*-", text):
            continue
        h = ln["top"] - ln["bottom"]
        if _KANA_ONLY.fullmatch(text) and any(
                b is not ln and (b["top"] - b["bottom"]) * 0.8 > h
                and b["top"] - 0.5 * h <= ln["bottom"] <= b["top"] + 1.2 * h
                and ln["left"] < b["right"] and ln["right"] > b["left"] for b in lines):
            continue
        out.append(ln)
    return out


def _pdf_paragraphs(lines: list[dict]) -> list[dict]:
    """One page's lines gathered into paragraphs, {text, lines, indented}: so that a heading, which
    has no full stop, is not run into the sentence under it.

    Where each line sits tells where a paragraph ends. Between a line and the next one below it:
    when the next begins with an indent (a full-width space, or one made by position: it starts
    further in; a first line set in by a character or two is followed by the rest of its
    paragraph, a line set in further, such as an equation, is not), when the gap between them is wider
    than usual, or when the line stops short of where the next one runs to; and anywhere the type
    changes size. A line that continues at the top of the next column is left joined."""
    if not lines:
        return []
    long = [ln for ln in lines if ln["n"] >= 4]
    if long and sum(ln["top"] - ln["foot"] > 2 * (ln["right"] - ln["left"]) for ln in long) * 2 > len(long):
        return _pdf_vertical(lines)
    heights = sorted(ln["top"] - ln["bottom"] for ln in lines)
    em = heights[len(heights) // 2] or 1.0
    steps = sorted(a["bottom"] - b["bottom"] for a, b in zip(lines, lines[1:]) if 0 < a["bottom"] - b["bottom"] < 4 * em)
    pitch = steps[len(steps) // 2] if steps else 1.7 * em
    groups = [[lines[0]]]
    for a, b in zip(lines, lines[1:]):
        below = b["bottom"] < a["bottom"] - 0.3 * em           # not the top of another column
        resized = abs((a["top"] - a["bottom"]) - (b["top"] - b["bottom"])) > 0.08 * em
        centred = (abs(a["left"] - b["left"]) > 0.8 * em
                   and abs((a["left"] + a["right"]) - (b["left"] + b["right"])) < 1.6 * em)   # lines set on one axis
        ends = b["text"].startswith("\u3000") or resized or (below and (
            a["bottom"] - b["bottom"] > 1.5 * pitch
            or (not centred and (b["left"] - a["left"] > 0.8 * em or a["left"] - b["left"] > 2.2 * em or a["right"] < b["right"] - 1.5 * em))))
        if ends:
            groups.append([])
        groups[-1].append(b)
    out = []
    for g in groups:
        text = ""
        for ln in g:
            s = ln["text"].strip()
            text += (" " if text and s and text[-1].isascii() and text[-1].isalnum() and s[0].isascii() and s[0].isalnum() else "") + s
        if text:
            # full: its last line runs to the edge of the page's text, as a line does that is cut off there
            # box, size: where it sits and how tall its type is (a book made of the PDF needs them)
            out.append(dict(text=text, lines=len(g), indented=g[0]["text"].startswith("\u3000"),
                            full=len(g) > 1 and g[-1]["right"] >= max(ln["right"] for ln in lines) - 1.5 * em,
                            size=sorted(ln["top"] - ln["bottom"] for ln in g)[len(g) // 2],
                            box=(min(ln["left"] for ln in g), min(ln["foot"] for ln in g), max(ln["right"] for ln in g), max(ln["top"] for ln in g))))
    return out


def _pdf_vertical(lines: list[dict]) -> list[dict]:
    """The same for a page written top to bottom: PDFium hands the columns over from the left, and
    they are read from the right. A paragraph ends where the next column begins with an indent, or
    the column stops short of the next one's foot."""
    lines = sorted(lines, key=lambda ln: -ln["left"])
    widths = sorted(ln["right"] - ln["left"] for ln in lines)
    em = widths[len(widths) // 2] or 1.0
    groups = [[lines[0]]]
    for a, b in zip(lines, lines[1:]):
        if b["text"].startswith("\u3000") or a["foot"] > b["foot"] + 1.5 * em or abs((a["right"] - a["left"]) - (b["right"] - b["left"])) > 0.15 * em:
            groups.append([])
        groups[-1].append(b)
    return [dict(text="".join(ln["text"].strip() for ln in g), lines=len(g), indented=g[0]["text"].startswith("\u3000"),
                 full=len(g) > 1 and g[-1]["foot"] <= min(ln["foot"] for ln in lines) + 1.5 * em, vertical=True,
                 size=sorted(ln["right"] - ln["left"] for ln in g)[len(g) // 2],
                 box=(min(ln["left"] for ln in g), min(ln["foot"] for ln in g), max(ln["right"] for ln in g), max(ln["top"] for ln in g))) for g in groups]


# A page of a picture book that is about the book, not of it: how to read the series, the colophon,
# the licence. Its Japanese is real, and far above the book's level.
NOT_THE_STORY = re.compile(r"多読の読み方|How to do Tadoku|発行日|奥付|ISBN|creativecommons\.org|クリエイティブ・コモンズ|All rights reserved", re.I)


def page_set(spec: str) -> set[int]:
    """"2, 11-12" as the page numbers it names (from 1)."""
    out = set()
    for a, b in re.findall(r"(\d+)\s*(?:[-\u2013]\s*(\d+))?", spec or ""):
        out.update(range(int(a), int(b or a) + 1) if int(b or a) - int(a) < 5000 else ())
    return out


def pdf_text(path: Path, skip: set[int] = frozenset(), story_only: bool = False) -> list[dict]:
    """A PDF's own text, read with PDFium (what a browser uses), as sentences with their page; []
    when there is no Japanese in it: a scan, or a file PDFium cannot open.

    PDFium rather than pypdf, which Anki Miner reads with, for two reasons. Many Japanese PDFs,
    made by publishing programs, name their characters only by number in the Adobe-Japan1
    collection, with no table back to text: pypdf returns nonsense for those, PDFium carries the
    collection's tables. And PDFium says where each line sits.

    The layout is used three ways: paragraphs end where it shows them to (_pdf_paragraphs); a line
    that repeats page after page, the running head, is left out; and a paragraph left unfinished at
    the foot of a page is joined to its other half on the next, past whatever stands between.

    skip: pages (from 1) whose text is left out. story_only: so are pages that are about the book
    (NOT_THE_STORY), as a picture book has at its front and back."""
    try:
        import pypdfium2  # noqa: PLC0415
        doc = pypdfium2.PdfDocument(str(path))
        pages = [pdf_body(_pdf_lines(doc[i].get_textpage())) for i in range(len(doc))]
        doc.close()
    except Exception:  # noqa: BLE001 - whatever is wrong with the file, the scan reader is next
        return []
    if sum(len(JAPANESE.findall(ln["text"])) for lines in pages for ln in lines) < 20:
        return []
    pages = [[] if n in skip or (story_only and NOT_THE_STORY.search(" ".join(ln["text"] for ln in lines))) else lines
             for n, lines in enumerate(pages, 1)]
    bare = lambda s: re.sub(r"[\d\s]", "", s)   # noqa: E731 - a running head differs only by its page number
    seen: dict = {}
    for lines in pages:
        for key in {bare(ln["text"]) for ln in lines}:
            seen[key] = seen.get(key, 0) + 1
    often = max(3, (len(pages) + 1) // 2)
    paras = [_pdf_paragraphs([ln for ln in lines if seen[bare(ln["text"])] < often or not bare(ln["text"])]) for lines in pages]
    done = lambda s: s[-1] in ocr._END          # noqa: E731, SLF001
    for here, after in zip(paras, paras[1:]):
        cut = next((q for q in reversed(here) if q.get("full") and not done(q["text"])), None)
        rest = next((q for q in after if q["lines"] > 1), None)
        if cut and rest and not rest["indented"] and all(q["lines"] == 1 or done(q["text"]) for q in here[here.index(cut) + 1:]):
            rest["text"] = cut["text"] + rest["text"]
            here.remove(cut)
    out = []
    for n, page in enumerate(paras, 1):
        for q in page:
            out += [dict(text=s.strip(), location=f"p.{n}") for s in re.findall(rf"[^。！？!?]+[{ocr._END}]*", q["text"]) if len(s.strip()) > 1]   # noqa: SLF001
    return out


_JA = "\u3040-\u30ff\u3400-\u9fff\uff00-\uffef\u3000-\u303f"


def tidy(text: str) -> str:
    """Japanese is written without spaces. A PDF's text often has one between every character (each
    glyph was placed separately), which splits words for the parser and spreads the sentence out on
    a card. Spaces between Japanese characters are removed; a full stop typed as "." after Japanese
    becomes "。"."""
    text = re.sub(rf"(?<=[{_JA}])[\s\u200b]+(?=[{_JA}])", "", text.strip())      # any kind of space: plain, thin, no-break
    return re.sub(rf"(?<=[{_JA}])\s*\.$", "。", text)


SPACED = re.compile(rf"(?:[{_JA}][\s\u200b]+){{4}}[{_JA}]")      # five Japanese characters in a row, each followed by a space


def requeue_spaced(con) -> list[int]:
    """Sources read before 0.4.2 whose text still has a space between every character: their words
    were split into single kanji, so they are queued to be read again. Returns their ids."""
    ids = []
    for s in con.execute("SELECT id FROM sources WHERE status='done' AND kind<>'deck'").fetchall():
        rows = con.execute("SELECT text FROM sentences WHERE source_id=? LIMIT 200", (s["id"],)).fetchall()
        if rows and sum(bool(SPACED.search(r["text"])) for r in rows) * 5 >= len(rows):
            con.execute("UPDATE sources SET status='queued', message=NULL WHERE id=?", (s["id"],))
            ids.append(s["id"])
    return ids


# ---- clips -------------------------------------------------------------------------------------
def cut_clips(con, source_id: int | None = None, tell=None) -> int:
    """Cut an audio clip for every sentence in a card's pool that has audio. Idempotent."""
    rows = con.execute(
        """SELECT DISTINCT s.id, s.start, s.end, src.media FROM card_sentences c JOIN sentences s ON s.id=c.sentence_id
           JOIN sources src ON src.id=s.source_id
           WHERE s.clip IS NULL AND s.start IS NOT NULL AND src.media IS NOT NULL""" +
        (" AND src.id=?" if source_id else ""), (source_id,) if source_id else ()).fetchall()
    n = 0
    for k, r in enumerate(rows):
        if tell:
            tell(k, len(rows))
        media, out = config.resolve(r["media"]), config.data_dir() / "clips" / f"s{r['id']}.mp3"
        if not media or not media.exists():
            continue
        start, dur = max(0.0, r["start"] - 0.15), (r["end"] - r["start"]) + 0.35
        p = subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-ss", f"{start:.3f}", "-t", f"{dur:.3f}",
                            "-i", str(media), "-vn", "-ac", "1", "-b:a", "64k", str(out)], capture_output=True)
        if p.returncode == 0 and out.exists():
            con.execute("UPDATE sentences SET clip=? WHERE id=?", (config.rel(out), r["id"]))
            n += 1
    return n


# ---- the whole job -------------------------------------------------------------------------------
# How far each source being read is: {source id: dict(step, steps, stage, done, total, unit)}. Kept
# in memory, not in the database, so it can be updated while the database is being written.
progress: dict[int, dict] = {}
STEPS = ("getting the text", "analysing", "storing the words", "making cards", "cutting audio clips")


QUIET = 120         # seconds without any progress after which the program writes down what it is doing
_stuck = {}


def stuck_log() -> Path:
    return config.data_dir() / "stuck.log"


def _watch(note: str | None):
    """Arm (or, with None, disarm) the watch on the work in progress. If nothing reports progress for
    QUIET seconds, where every thread of the program is at that moment is written to stuck.log, and
    again every QUIET seconds. It works even when the program is too busy to answer the browser."""
    try:
        if note is None:
            faulthandler.cancel_dump_traceback_later()
            return
        f = _stuck.get("file")
        if f is None or f.closed:
            p = stuck_log()
            if p.exists() and p.stat().st_size > 1_000_000:
                p.unlink()
            f = _stuck["file"] = open(p, "a", encoding="utf-8")       # kept open: the watch writes to it from outside Python
        if note != _stuck.get("note"):
            _stuck["note"] = note
            f.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] {note}\n")
            f.flush()
        faulthandler.dump_traceback_later(QUIET, repeat=True, file=f)
    except Exception:  # noqa: BLE001 - a watch that cannot be set must not stop the work
        pass


def steps_for(src) -> int:
    """Four steps, or five for a source with a recording."""
    return 5 if src["kind"] in ("video-url", "media") or src["media"] else 4


class _Counted:
    """A parser that works through a long text in pieces and says how far it is. The source is
    parsed for its score and again for its words; the second time the answer is already here."""
    PIECE = 150

    def __init__(self, parser, tell, after=None):
        self.parser, self.tell, self.after, self.last = parser, tell, after, None

    def parse(self, texts: list[str]):
        if self.last and self.last[0] == texts:
            return self.last[1]
        out = []
        for i in range(0, len(texts), self.PIECE):
            out += self.parser.parse(texts[i:i + self.PIECE])
            self.tell("analysing", min(i + self.PIECE, len(texts)), len(texts))
        if self.after:
            out = self.after(out)               # the edition's own readings, where it gives them
        self.last = (list(texts), out)
        return out


def process(source_id: int, dic, parser) -> None:
    """Process one queued source from start to finish. Errors are recorded on the source, not raised."""
    state = progress[source_id] = dict(step=1, steps=4, stage="", done=0, total=0, unit="", at=time.time())

    def stage(text, done=0, total=0, step=None, unit="sentences"):
        """Say where the work is. A new stage is also written to the database; counts within one are not."""
        new = text != state["stage"]
        state.update(stage=text, done=done, total=total, unit=unit, step=step or state["step"], at=time.time())
        if state["step"] > 1:                    # step 1 may rightly be silent for long: a download, speech recognition
            _watch(f"source {source_id}, step {state['step']} of {state['steps']}: {text}")
        if new:
            with db.session() as c:
                c.execute("UPDATE sources SET status='processing', stage=? WHERE id=?", (text, source_id))
    try:
        with db.session() as con:
            src = con.execute("SELECT * FROM sources WHERE id=?", (source_id,)).fetchone()
        state["steps"] = steps_for(src)
        stage("starting")
        sentences, updates = sentences_for(src, stage, dic, parser)
        raw = src["kind"] not in ("saved", "aozora")          # an edition, or a sentence you chose yourself, is taken as it is
        for s in sentences:
            s["text"] = tidy(s["text"])
            if raw and not s.get("ruby"):
                s["text"] = quality.clean(s["text"])
        # a word looked up in the reader is saved with itself as its sentence: one character is enough there
        sentences = [s for s in sentences if (1 < len(s["text"]) or not raw) and len(s["text"]) <= 400 and JAPANESE.search(s["text"])]
        if not sentences:
            raise RuntimeError("No Japanese text was found in this source.")
        stage("analysing", 0, len(sentences), step=2)
        parser = _Counted(parser, stage, aozora.Readings(dic, sentences).apply if any(s.get("ruby") for s in sentences) else None)
        parser.parse([s["text"] for s in sentences])       # the long part, done before the database is held; kept for the two uses below
        stage("storing the words", 0, len(sentences), step=3)
        with db.session() as con:
            for k, v in updates.items():
                if v:
                    con.execute(f"UPDATE sources SET {k}=? WHERE id=?", (v, source_id))
            before = analyze.score_text(con, dic, parser, [s["text"] for s in sentences])
            analyze.remember_score(con, source_id, before)
            analyze.analyze_source(con, dic, parser, source_id, sentences, lambda d, n: stage("storing the words", d, n))
            if raw:                                         # debris, reference lists, labels: counted, but never a card's sentence
                kept = {r[0] for r in con.execute("SELECT text FROM kept WHERE source_id=?", (source_id,))}
                for text in {s["text"] for s in sentences} - kept:
                    why = quality.poor(text)
                    if why:
                        con.execute("INSERT OR IGNORE INTO rejected(source_id, text, why) VALUES(?,?,?)", (source_id, text, why))
        stage("making cards", step=4)
        with db.session() as con:
            analyze.rebuild_cards(con, lambda d, n: stage("making cards", d, n, unit=""))
        if state["steps"] == 5:
            stage("cutting audio clips", step=5)
        with db.session() as con:
            cut_clips(con, tell=(lambda d, n: stage("cutting audio clips", d, n, unit="clips")) if state["steps"] == 5 else None)
            con.execute("UPDATE sources SET status='done', stage=NULL, message=NULL WHERE id=?", (source_id,))
    except Exception as e:  # noqa: BLE001 - one bad source must not stop the queue
        traceback.print_exc()
        msg = (str(e) if type(e) is RuntimeError else f"{type(e).__name__}: {e}")[:600]
        if "speech model" in msg:
            msg = ("This source needs speech recognition, and the speech model is not installed yet. "
                   "Install it on the Settings page (about 3 GB), then press Try again.")
        with db.session() as con:
            con.execute("UPDATE sources SET status='error', stage=NULL, message=? WHERE id=?", (msg, source_id))
    finally:
        _watch(None)
        progress.pop(source_id, None)


def delete_source(con, source_id: int):
    for r in con.execute("SELECT clip FROM sentences WHERE source_id=? AND clip IS NOT NULL", (source_id,)):
        p = config.resolve(r["clip"])
        if p and p.exists():
            p.unlink()
    pages.delete(con, [r[0] for r in con.execute("SELECT id FROM inbox WHERE source_id=?", (source_id,)).fetchall()])
    made = config.data_dir() / "books" / str(source_id)         # an EPUB made here; a file you added stays in media
    if made.is_dir():
        shutil.rmtree(made)
    for t in ("occ", "sentences", "unverified", "source_tags", "rejected", "kept"):
        con.execute(f"DELETE FROM {t} WHERE source_id=?", (source_id,))
    con.execute("DELETE FROM cards WHERE source_id=?", (source_id,))
    con.execute("DELETE FROM sources WHERE id=?", (source_id,))
    # Items first met in the deleted source now belong to the earliest source that still has them.
    con.execute("UPDATE items SET first_source=(SELECT MIN(source_id) FROM occ WHERE item_id=items.id) "
                "WHERE kind='word' AND first_source=?", (source_id,))
    con.execute("""UPDATE items SET first_source=(SELECT MIN(o.source_id) FROM word_kanji wk JOIN occ o ON o.item_id=wk.word_id
                   WHERE wk.kanji_id=items.id) WHERE kind='kanji' AND first_source=?""", (source_id,))
    analyze.rebuild_cards(con)
